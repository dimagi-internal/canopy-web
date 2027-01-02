"""The time limit on a runner leaving (`runner_leave._cut_off`, `carry_on.py`): running work
is given its minutes, then stopped, and it moves only once the box says it stopped; it
carries on where it lands, for whoever it was for, and nothing of it is dropped or run twice.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agent_tasks.models import AgentTask
from apps.agents.models import Agent
from apps.canopy_sessions import carry_on, control, handoff, person_wrote, runner_leave, staleness
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionHandoff
from apps.harness import auto_debug, services, triggers
from apps.harness import initiator as who
from apps.harness import runner_requirements as rr
from apps.harness.models import AgentSchedule, Runner, RunnerLeave, Turn
from apps.harness.turn_close import close_turn
from apps.workspaces.models import WorkspaceMembership

from .fixtures.runner_leave import _bound_to, _runner, _session, _turn, ctx  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = ctx


def _leave(ctx, **body):  # noqa: F811 — the fixture's name
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data={"to_runner": "cloud-new", **body},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    return r.json()


def _row(ctx):  # noqa: F811
    return RunnerLeave.objects.get(runner=ctx.old)


def _past_deadline(ctx):  # noqa: F811
    RunnerLeave.objects.filter(runner=ctx.old).update(deadline=timezone.now() - dt.timedelta(seconds=1))


def _asked(turn) -> list[dict]:
    return [e.payload for e in turn.events.filter(kind="cancel_requested")]


def _age_stop(ctx, session, *, first=None, asked=None):  # noqa: F811
    row = _row(ctx)
    stop = row.stops[str(session.pk)]
    for key, ago in (("first_at", first), ("asked_at", asked)):
        if ago is not None:
            stop[key] = (timezone.now() - ago).isoformat()
    row.save(update_fields=["stops"])


def _box_reports_stopped(turn, capture):
    with capture(execute=True):
        services.finish_turn(turn, status=Turn.CANCELLED, result_note="stopped")


# --- the limit itself -----------------------------------------------------------------

def test_the_limit_defaults_to_thirty_minutes_and_a_retry_keeps_the_running_deadline(ctx):  # noqa: F811
    out = _leave(ctx)
    assert out["time_limit_minutes"] == 30
    deadline = _row(ctx).deadline
    assert abs(deadline - timezone.now() - dt.timedelta(minutes=30)) < dt.timedelta(seconds=30)

    _past_deadline(ctx)
    was = _row(ctx).deadline
    assert _leave(ctx)["time_limit_minutes"] == 30 and _row(ctx).deadline == was

    # Naming one changes it, counted from now; 0 says no limit.
    _leave(ctx, time_limit_minutes=5)
    assert _row(ctx).deadline > timezone.now() + dt.timedelta(minutes=4)
    out = _leave(ctx, time_limit_minutes=0)
    assert out["time_limit_minutes"] is None and out["deadline"] is None
    assert _leave(ctx)["deadline"] is None, "a retry does not put a limit back"
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data={"time_limit_minutes": -1},
                   content_type="application/json")
    assert r.status_code == 422


def test_up_to_the_deadline_nothing_is_stopped_and_with_no_limit_nothing_ever_is(ctx):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    out = _leave(ctx)
    runner_leave.tick()
    assert _asked(running) == [] and out["remaining"] == 1 and "is stopped at" in out["summary"]
    RunnerLeave.objects.filter(runner=ctx.old).update(deadline=None)
    runner_leave.tick()
    assert _asked(running) == [] and _bound_to(s) == ctx.old.id


# --- past it: stopped, then moved, then carried on ---------------------------------------------

def test_past_the_deadline_a_run_is_stopped_then_moved_and_carries_on(
        ctx, django_capture_on_commit_callbacks, monkeypatch):  # noqa: F811
    debugged = []
    monkeypatch.setattr(auto_debug, "on_turn_failed", debugged.append)
    s = _session(ctx)
    asker = User.objects.create_user("ann", "ann@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=asker, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now(),
                    enqueued_by=asker, **who.for_user(asker, via="chat", assurance=who.SESSION).fields())
    Turn.objects.filter(pk=running.pk).update(prompt="Send the March report to the partner")
    _leave(ctx)
    msg = _turn(s)  # a message sent while it ran

    _past_deadline(ctx)
    runner_leave.tick()
    (asked,) = _asked(running)
    assert asked == {"by": runner_leave.STOPPED_BY, "for": "move"}
    assert _bound_to(s) == ctx.old.id and not SessionHandoff.objects.exists(), "not while it writes"
    out = ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").json()
    assert "being stopped" in out["sessions"][0]["why"] and "being stopped" in out["summary"]
    msg.refresh_from_db()
    assert msg.status == Turn.QUEUED, "a waiting message is nobody's to withdraw"
    runner_leave.tick()
    assert len(_asked(running)) == 1, "not asked again on every pass"

    _box_reports_stopped(running, django_capture_on_commit_callbacks)
    assert _bound_to(s) == ctx.new.id, "moved the moment the box reported it"
    assert debugged == [], "a run stopped to be moved is not a failure"
    h = SessionHandoff.objects.get(session=s)
    assert h.carry_on and h.carries_on_from_id == running.pk
    assert h.capture_status == SessionHandoff.PENDING, "packed after the stop"

    out = ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").json()
    assert (out["moved"], out["stopped"], out["finished"]) == (1, 1, 0)
    assert out["sessions"][0]["ended"] == "stopped" and "1 stopped" in out["summary"]

    turn = handoff.settle(h).turn
    assert "was stopped part way" in turn.prompt and "carry on with it" in turn.prompt
    assert "email or message sent" in turn.prompt and "from the beginning" in turn.prompt
    assert "Send the March report to the partner" in turn.prompt
    assert "do not start new work" not in turn.prompt and "and wait.\n" not in turn.prompt
    assert carry_on.NOBODY_HERE not in turn.prompt, "a person is there to answer"
    # It works for the person the stopped run worked for, not whoever replaces the machine.
    assert (turn.initiator_user, turn.enqueued_by) == (asker, asker)
    assert turn.origin_ref["continues_turn"] == str(running.pk)


def test_an_idle_session_still_reports_and_waits(ctx):  # noqa: F811
    s = _session(ctx)
    out = _leave(ctx)
    assert (out["finished"], out["stopped"]) == (1, 0) and out["sessions"][0]["ended"] == "finished"
    assert handoff.settle(SessionHandoff.objects.get(session=s)).turn is None  # until someone writes
    turn = handoff.wake(s.pk).turn
    assert "do not start" in turn.prompt and "and wait" in turn.prompt and "stopped part way" not in turn.prompt
    assert turn.initiator_user == ctx.user


def test_a_run_that_finished_before_the_stop_reached_it_counts_as_finished(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    with django_capture_on_commit_callbacks(execute=True):
        services.finish_turn(running, status=Turn.DONE)
    assert not SessionHandoff.objects.get(session=s).carry_on
    assert runner_leave.report(_row(ctx))["finished"] == 1


def test_work_a_person_stopped_is_not_started_again(ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    services.cancel_turn(running, by="JJ")
    _box_reports_stopped(running, django_capture_on_commit_callbacks)
    assert not SessionHandoff.objects.get(session=s).carry_on


# --- a stop that does not take -----------------------------------------------------------------

def test_a_stop_is_asked_again_then_refused_and_the_session_still_moves_when_it_ends(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    _age_stop(ctx, s, asked=runner_leave.STOP_RETRY)
    runner_leave.tick()
    assert len(_asked(running)) == 2

    _age_stop(ctx, s, first=runner_leave.STOP_GIVE_UP, asked=runner_leave.STOP_RETRY)
    runner_leave.tick()
    out = runner_leave.report(_row(ctx))
    assert out["refused"] == 1 and not out["done"] and "has not" in out["sessions"][0]["why"]
    assert len(_asked(running)) == 2 and _bound_to(s) == ctx.old.id

    _box_reports_stopped(running, django_capture_on_commit_callbacks)
    assert _bound_to(s) == ctx.new.id and SessionHandoff.objects.get(session=s).carry_on


def test_a_run_whose_stop_the_box_never_reported_is_not_moved_until_someone_retries(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    with django_capture_on_commit_callbacks(execute=True):  # what the lease sweep does
        close_turn(running, Turn.CANCELLED, from_states=[Turn.RUNNING], event={"reason": "lease_expired"})
    out = runner_leave.report(_row(ctx))
    assert out["refused"] == 1 and "never reported" in out["sessions"][0]["why"]
    assert _bound_to(s) == ctx.old.id

    assert _leave(ctx)["moved"] == 1  # a person looked, and the work still carries on
    assert SessionHandoff.objects.get(session=s).carry_on


# --- only what can move is stopped ----------------------------------------------------------------

def test_a_run_is_not_stopped_for_a_session_that_cannot_move_now(ctx):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    Runner.objects.filter(pk=ctx.new.pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=1))
    runner_leave.tick()
    assert _asked(running) == []
    assert "nothing would carry on" in runner_leave.report(_row(ctx))["sessions"][0]["why"]
    Runner.objects.filter(pk=ctx.new.pk).update(status=Runner.RETIRED)
    runner_leave.tick()
    assert _asked(running) == [] and runner_leave.report(_row(ctx))["refused"] == 1


def test_a_sensitive_conversation_is_never_stopped(ctx):  # noqa: F811
    s = _session(ctx, metadata={rr.METADATA_KEY: [rr.SENSITIVE_DATA]})
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    assert _asked(running) == []
    assert "sensitive" in runner_leave.report(_row(ctx))["sessions"][0]["why"]


def test_a_job_is_left_to_end_and_the_box_waits_for_it(ctx):  # noqa: F811
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ctx.ws, owner=ctx.user)
    job = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_CANOPY_SCHEDULER, idempotency_key="j",
                              job="nightly", job_repo="a/b", status=Turn.RUNNING, claimed_by=ctx.old,
                              claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    out = runner_leave.report(_row(ctx))
    assert _asked(job) == [] and out["executing"] == 1 and not out["done"]


def test_cancelling_the_leave_has_a_stopped_run_carry_on_where_it_is(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    runner_leave.cancel(ctx.old)
    _box_reports_stopped(running, django_capture_on_commit_callbacks)
    (again,) = Turn.objects.filter(chat_session=s, status=Turn.QUEUED)
    assert "still on the same machine" in again.prompt and again.pinned_runner_id is None
    assert _bound_to(s) == ctx.old.id


# --- blocked on a person ----------------------------------------------------------------------------

def test_a_session_waiting_for_an_answer_moves_at_once_and_asks_again(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    RunnerBinding.objects.filter(session=s).update(pending_question={
        "source": "acp", "question": "Which region first?", "options": [
            {"number": 1, "label": "Kano", "description": "the bigger one"}, {"number": 2, "label": "Borno"}]})
    out = _leave(ctx, time_limit_minutes=0)  # whatever the limit
    assert len(_asked(running)) == 1 and "waiting for a person" in out["sessions"][0]["why"]

    _box_reports_stopped(running, django_capture_on_commit_callbacks)
    out = runner_leave.report(_row(ctx))
    assert (out["asking"], out["stopped"]) == (1, 0)
    turn = handoff.settle(SessionHandoff.objects.get(session=s)).turn
    assert "Which region first?" in turn.prompt and "- Kano: the bigger one" in turn.prompt
    assert "Ask the question again" in turn.prompt


def test_a_question_someone_has_answered_or_a_subagent_still_working_is_work_in_progress(ctx):  # noqa: F811
    for key, extra in (("answered", {"pending_answer": {"id": "x", "option": 1}}),
                       ("busy", {"subagents": [{"agent_id": "a", "state": "running"}]})):
        s = _session(ctx, key)
        _turn(s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
        RunnerBinding.objects.filter(session=s).update(
            pending_question={"source": "acp", "question": "Which?", "options": []}, **extra)
    _leave(ctx)
    assert not Turn.objects.filter(events__kind="cancel_requested").exists()


# --- scheduled, mail and agent-task work ---------------------------------------------------------------

def _agent_session(ctx, **turn):  # noqa: F811
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ctx.ws, owner=ctx.user)
    s = _session(ctx, "c-turn-1", agent=agent)
    t = Turn.objects.create(agent=agent, idempotency_key="a1", session_key="c-turn-1", canopy_session=s,
                            status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now(),
                            prompt="/echo:turn", **{"origin": Turn.ORIGIN_API, **turn})
    return agent, s, t


def test_a_scheduled_run_carries_on_once_and_is_not_another_occurrence(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    agent, s, run = _agent_session(
        ctx, origin=Turn.ORIGIN_CANOPY_SCHEDULER, **who.system(via="trigger", accountable=ctx.user).fields())
    sched = AgentSchedule.objects.create(agent=agent, name="daily", cron="0 9 * * *", prompt="/echo:turn",
                                         created_by=ctx.user, turn_mode="auto")
    Turn.objects.filter(pk=run.pk).update(origin_ref={"schedule_id": sched.pk, "schedule_name": "daily"})
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    _box_reports_stopped(run, django_capture_on_commit_callbacks)
    turn = handoff.settle(SessionHandoff.objects.get(session=s)).turn
    assert "schedule_id" not in turn.origin_ref and triggers.of_turn(turn) == sched
    assert triggers.describe(turn)["kind"] == "cron" and turn.initiator_kind == who.SYSTEM
    assert Turn.objects.filter(origin_ref__schedule_id=sched.pk).count() == 1
    assert Turn.objects.filter(status=Turn.QUEUED).count() == 1
    # Some of its work stayed behind, and it waited for an answer in a chat nobody reads.
    assert carry_on.NOBODY_HERE in turn.prompt
    assert carry_on.NOBODY_HERE in carry_on.brief(source="x", turn=turn, question=None), "moved again, still nobody"


def test_an_agent_task_goes_on_with_the_turn_that_carries_on(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    agent, s, run = _agent_session(ctx, **who.for_user(ctx.user, via="api", assurance=who.PAT).fields())
    task = AgentTask.objects.create(agent=agent, name="x", instructions="do", input={}, output_schema={},
                                    timeout_s=3600, deadline_at=timezone.now() + dt.timedelta(hours=1),
                                    created_by=ctx.user, turn=run, status=AgentTask.RUNNING)
    Turn.objects.filter(pk=run.pk).update(origin_ref={"agent_task": str(task.pk)})
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    run.refresh_from_db()
    _box_reports_stopped(run, django_capture_on_commit_callbacks)
    task.refresh_from_db()
    assert task.status == AgentTask.RUNNING, "the work is not over"
    turn = handoff.settle(SessionHandoff.objects.get(session=s)).turn
    task.refresh_from_db()
    assert task.turn_id == turn.pk


def test_a_mail_run_in_a_session_of_its_own_is_stopped_and_moved(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    _agent, s, run = _agent_session(ctx, origin=Turn.ORIGIN_EMAIL)
    anchor = Session.objects.create(workspace=ctx.ws, created_by=ctx.user)
    Turn.objects.filter(pk=run.pk).update(agent=None, chat_session=anchor)
    run.refresh_from_db()
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    assert len(_asked(run)) == 1
    _box_reports_stopped(run, django_capture_on_commit_callbacks)
    assert _bound_to(s) == ctx.new.id


def test_work_for_someone_who_lost_the_agent_is_reported_not_carried_on(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    stranger = User.objects.create_user("x", "x@elsewhere.org", "pw")
    _agent, s, run = _agent_session(ctx, **who.for_user(stranger, via="chat", assurance=who.SESSION).fields())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    _box_reports_stopped(run, django_capture_on_commit_callbacks)
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    assert not h.carry_on and h.turn.status == Turn.QUEUED and h.turn.initiator_user == ctx.user
    assert "Do not carry on" in h.turn.prompt and "continues_turn" not in h.turn.origin_ref


@pytest.mark.parametrize("checks", [0, 2])
def test_a_scheduled_auto_run_cut_off_carries_on_though_its_session_reads_as_finished(
        ctx, django_capture_on_commit_callbacks, checks):  # noqa: F811
    """29 December 2026: an unattended run's session is no longer listed once nothing runs in it, so two cut runs
    were taken for closed conversations, parked on the new machine, and nobody carried on."""
    services.heartbeat(ctx.old, active_turn_ids=[], pack_check=checks)
    agent, s, run = _agent_session(
        ctx, origin=Turn.ORIGIN_CANOPY_SCHEDULER, turn_mode="auto",
        **who.system(via="trigger", accountable=ctx.user).fields())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    if checks:   # it is stopped once the box has said its folder can be packed
        ctx.c.post(f"/api/harness/runners/{ctx.old.id}/pack-checks", content_type="application/json",
                   data={"session_id": str(s.pk), "ok": True, "why": "", "work": True})
        runner_leave.tick()
    assert len(_asked(run)) == 1
    with django_capture_on_commit_callbacks() as after:
        services.finish_turn(run, status=Turn.CANCELLED, result_note="stopped on request \u2014 I was merging.")
    assert not staleness.active(Session.objects.filter(pk=s.pk)).exists(), "the case: it reads as finished"
    for hook in after:
        hook()
    h = SessionHandoff.objects.get(session=s)
    assert h.carry_on and h.carries_on_from_id == run.pk and not h.closed_session and not h.quiet
    turn = handoff.settle(h).turn
    assert turn is not None and "carry on with it" in turn.prompt
    out = ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").json()
    assert (out["stopped"], out["finished"], out["closed_to_check"]) == (1, 0, 0)
    run.refresh_from_db()
    assert "move" in run.result_note and "on request" not in run.result_note
    assert run.result_note.endswith("I was merging.")


def test_a_laptops_note_names_the_move_too(ctx):  # noqa: F811
    _agent, _s, run = _agent_session(ctx)
    services.cancel_turn(run, by=runner_leave.STOPPED_BY, for_move=True)
    services.finish_turn(run, status=Turn.CANCELLED, result_note="cancelled by user")
    run.refresh_from_db()
    assert run.result_note == services.MOVED_NOTE


def test_a_run_a_person_stopped_still_says_it_was_stopped_on_request(ctx):  # noqa: F811
    _agent, _s, run = _agent_session(ctx)
    services.cancel_turn(run, by="ann")
    services.finish_turn(run, status=Turn.CANCELLED, result_note="stopped on request")
    run.refresh_from_db()
    assert run.result_note == "stopped on request"


def _cut_and_moved(ctx, capture):  # noqa: F811
    """A scheduled auto run, stopped by the leave of its box and moved: (its session, the run, the move)."""
    _agent, s, run = _agent_session(
        ctx, origin=Turn.ORIGIN_CANOPY_SCHEDULER, turn_mode="auto",
        **who.system(via="trigger", accountable=ctx.user).fields())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    _box_reports_stopped(run, capture)
    return s, run, SessionHandoff.objects.get(session=s)


@pytest.mark.parametrize("settled", [True, False], ids=["its turn waits", "still being packed"])
def test_the_new_box_replaced_before_it_starts_the_work_hands_it_on_again(
        ctx, django_capture_on_commit_callbacks, settled):  # noqa: F811
    s, run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    if settled:
        handoff.settle(h)
    third = _runner("cloud-third", ctx.user, ctx.ws)
    RunnerLeave.objects.create(runner=ctx.new, to_runner=third, started_by=ctx.user)
    runner_leave.tick()
    assert _bound_to(s) == third.pk
    turn = handoff.settle(SessionHandoff.objects.get(session=s)).turn
    assert turn is not None and turn.status == Turn.QUEUED and turn.pinned_runner_id == third.pk
    assert "carry on with it" in turn.prompt and turn.origin_ref["continues_turn"] == str(run.pk)
    assert Turn.objects.filter(status=Turn.QUEUED).count() == 1, "carried on once"


def test_work_a_person_stopped_while_it_waited_on_the_new_box_is_not_handed_on(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    services.cancel_turn(handoff.settle(h).turn)
    third = _runner("cloud-third", ctx.user, ctx.ws)
    RunnerLeave.objects.create(runner=ctx.new, to_runner=third, started_by=ctx.user)
    runner_leave.tick()
    for moved in SessionHandoff.objects.filter(session=s, settled_at__isnull=True):
        handoff.settle(moved)
    assert not Turn.objects.filter(status=Turn.QUEUED).exists()


@pytest.mark.parametrize("ended", ["stopped", "closed"])
def test_a_person_who_ends_it_while_the_old_box_still_packs_is_obeyed(
        ctx, django_capture_on_commit_callbacks, ended):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    if ended == "stopped":
        assert control.stop_session(s, by="ann") == "turns"
    else:
        control.archive_session(s)
    h = handoff.settle(SessionHandoff.objects.get(pk=h.pk))
    assert h.parked and not h.carry_on and "do not carry on" in h.brief
    assert not Turn.objects.filter(status=Turn.QUEUED).exists()


def test_the_work_waits_while_the_new_box_leaves_with_nowhere_to_go(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    turn = handoff.settle(h).turn
    Runner.objects.filter(pk=ctx.old.pk).update(status=Runner.RETIRED)
    RunnerLeave.objects.create(runner=ctx.new, to_any=True, started_by=ctx.user)
    RunnerBinding.objects.filter(session=s).update(transferred_at=timezone.now() - dt.timedelta(hours=1))
    runner_leave.tick()
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED
    assert not runner_leave.report(RunnerLeave.objects.get(runner=ctx.new))["done"], "the box is kept for it"
    runner_leave.cancel(ctx.new)
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED and _bound_to(s) == ctx.new.pk


def _writes(ctx, session, text="never mind, stop this work"):  # noqa: F811
    return services.enqueue_turn(session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key=f"said:{text}",
                                 prompt=text, initiator=who.for_user(ctx.user, via="chat", assurance=who.SESSION))[0]


@pytest.mark.parametrize("settled", [True, False], ids=["its turn waits", "still being packed"])
def test_a_message_written_during_the_move_comes_before_the_work(
        ctx, django_capture_on_commit_callbacks, settled):  # noqa: F811
    """"never mind" was read only after the new machine had carried on with the work it ended."""
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    if settled:
        handoff.settle(h)
    said = _writes(ctx, s)
    h = SessionHandoff.objects.get(pk=h.pk)
    h = h if settled else handoff.settle(h)
    h.turn.refresh_from_db()
    assert not h.carry_on and h.turn.status == Turn.QUEUED and h.turn.created_at != said.created_at
    assert carry_on.WROTE_BRIEF in h.turn.prompt and "carry on with it and finish it.\n\nFirst" in h.turn.prompt
    assert carry_on.NOT_A_REFUSAL in h.turn.prompt, "they may ask for nothing else, and then it goes on"
    assert "Nobody asked for the work to stop: carry on" not in h.turn.prompt
    said.refresh_from_db()
    assert said.status == Turn.QUEUED, "and their message still runs"


def test_a_message_of_before_the_cut_does_not_hold_the_work(ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s, run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    old = _writes(ctx, s)
    Turn.objects.filter(pk=old.pk).update(created_at=run.created_at - dt.timedelta(hours=1), status=Turn.DONE)
    assert handoff.settle(h).carry_on


@pytest.mark.parametrize("settled", [True, False], ids=["its turn waits", "still being packed"])
def test_a_line_typed_in_the_terminal_during_the_move_ends_the_work(
        ctx, django_capture_on_commit_callbacks, settled):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    if settled:
        handoff.settle(h)
    now = timezone.now()
    Message.objects.create(session=s, turn_index=9000, role="user", typed=True, plaintext="leave that",
                           content={"text": "leave that", "record": {"at": now.isoformat()}})
    person_wrote.typed_in_the_terminal(s, [9000])
    h = SessionHandoff.objects.get(pk=h.pk)
    h = h if settled else handoff.settle(h)
    h.turn.refresh_from_db()
    assert not h.carry_on and carry_on.TYPED_BRIEF in h.turn.prompt


@pytest.mark.parametrize("settled", [True, False], ids=["its turn waits", "still being packed"])
def test_cancelling_the_run_that_was_cut_ends_its_work(ctx, django_capture_on_commit_callbacks, settled):  # noqa: F811
    s, run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    if settled:
        handoff.settle(h)
    assert ctx.c.post(f"/api/harness/turns/{run.pk}/cancel").status_code == 200
    h = SessionHandoff.objects.get(pk=h.pk)
    h = h if settled else handoff.settle(h)
    assert not h.carry_on and "do not carry on" in h.brief
    waiting = Turn.objects.filter(status=Turn.QUEUED)
    assert waiting.count() == int(settled) and all("do not carry on" in t.prompt for t in waiting)


def _cut_with_nowhere_to_go(ctx, capture):  # noqa: F811
    """A scheduled run stopped by a leave to any box, and no box is online when it ends: (its session, the run)."""
    _agent, s, run = _agent_session(ctx, origin=Turn.ORIGIN_CANOPY_SCHEDULER, turn_mode="auto",
                                    **who.system(via="trigger", accountable=ctx.user).fields())
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    RunnerLeave.objects.filter(runner=ctx.old).update(to_runner=None, to_any=True)
    Runner.objects.filter(pk=ctx.new.pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=1))
    _box_reports_stopped(run, capture)
    assert _bound_to(s) == ctx.old.pk, "the case: it cannot move yet"
    return s, run


@pytest.mark.parametrize("stops", [True, False])
def test_a_stop_while_the_cut_run_has_nowhere_to_go_holds_when_a_box_is_back(
        ctx, django_capture_on_commit_callbacks, stops):  # noqa: F811
    s, run = _cut_with_nowhere_to_go(ctx, django_capture_on_commit_callbacks)
    if stops:
        assert ctx.c.post(f"/api/canopy-sessions/{s.pk}/stop").status_code == 200
    Runner.objects.filter(pk=ctx.new.pk).update(last_heartbeat_at=timezone.now())
    runner_leave.tick()
    for h in SessionHandoff.objects.filter(session=s, settled_at__isnull=True):
        handoff.settle(h)
    assert Turn.objects.filter(status=Turn.QUEUED, origin_ref__continues_turn=str(run.pk)).exists() is not stops


@pytest.mark.parametrize("did", ["nothing", "stop", "cancel", "write"])
def test_a_leave_called_off_after_the_cut_goes_by_what_a_person_did_since(
        ctx, django_capture_on_commit_callbacks, did):  # noqa: F811
    s, run = _cut_with_nowhere_to_go(ctx, django_capture_on_commit_callbacks)
    if did == "stop":
        control.stop_session(Session.objects.get(pk=s.pk), by="ann")
    elif did == "cancel":
        ctx.c.post(f"/api/harness/turns/{run.pk}/cancel")
    elif did == "write":
        _writes(ctx, s)
    runner_leave.cancel(ctx.old)
    on = Turn.objects.filter(status=Turn.QUEUED, origin_ref__continues_turn=str(run.pk)).first()
    assert (on is None) == (did in ("stop", "cancel"))
    assert on is None or (carry_on.WROTE_HERE in on.prompt) == (did == "write")


def test_a_message_taken_back_while_the_old_box_packs_does_not_hold_the_work(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    assert ctx.c.post(f"/api/harness/turns/{_writes(ctx, s).pk}/cancel").status_code == 200
    assert handoff.settle(h).carry_on


def test_an_agent_task_follows_the_turn_that_waits_for_a_message(ctx, django_capture_on_commit_callbacks):  # noqa: F811
    agent, s, run = _agent_session(ctx, **who.for_user(ctx.user, via="api", assurance=who.PAT).fields())
    now = timezone.now()
    task = AgentTask.objects.create(agent=agent, name="x", instructions="do", input={}, output_schema={},
                                    timeout_s=3600, deadline_at=now + dt.timedelta(hours=1), created_by=ctx.user, turn=run,
                                    status=AgentTask.RUNNING)
    Turn.objects.filter(pk=run.pk).update(origin_ref={"agent_task": str(task.pk)})
    _leave(ctx)
    _past_deadline(ctx)
    runner_leave.tick()
    run.refresh_from_db()
    _box_reports_stopped(run, django_capture_on_commit_callbacks)
    _writes(ctx, s, "please also cc me")
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    task.refresh_from_db()
    assert not h.carry_on and task.turn_id == h.turn_id


def test_files_and_work_go_on_to_a_second_machine_after_a_message_too(
        ctx, django_capture_on_commit_callbacks):  # noqa: F811
    s, _run, h = _cut_and_moved(ctx, django_capture_on_commit_callbacks)
    SessionHandoff.objects.filter(pk=h.pk).update(capture_status=SessionHandoff.CAPTURED, manifest={"branch": "b"})
    handoff.settle(SessionHandoff.objects.get(pk=h.pk))
    said = _writes(ctx, s, "also check the tests")
    third = _runner("cloud-third", ctx.user, ctx.ws)
    RunnerLeave.objects.create(runner=ctx.new, to_runner=third, started_by=ctx.user)
    runner_leave.tick()
    turn = handoff.settle(SessionHandoff.objects.get(session=s)).turn
    assert _bound_to(s) == third.pk and turn.pinned_runner_id == third.pk
    assert "NO SNAPSHOT" not in turn.prompt and carry_on.WROTE_BRIEF in turn.prompt
    said.refresh_from_db()
    assert said.status == Turn.QUEUED and Turn.objects.filter(status=Turn.QUEUED).count() == 2
