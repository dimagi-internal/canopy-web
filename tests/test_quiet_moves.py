"""Emptying a machine wakes nobody (`canopy_sessions/handoff.py`, `park` / `wake`).

An idle chat's files are saved on canopy-web and its old machine is free to go; no agent
starts on the new one until someone writes. Then the saved work goes in first, and their
message after it. The saved copy is the only one, so nothing may lose it in between: not a
second move, not the archive clean-up, not a message that slips past.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import uuid

import pytest
from django.utils import timezone

from apps.canopy_sessions import carry_on, closed_work, handoff, handoff_report, lifecycle, placement, runner_leave, send, staleness
from apps.canopy_sessions.models import HandoffArchive, Message, RunnerBinding, SessionHandoff
from apps.harness import claim, services
from apps.harness.models import Runner, RunnerLeave, Turn
from apps.harness.turn_close import close_turn

from .fixtures.runner_leave import _bound_to, _runner, _session, _turn, ctx  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = (ctx,)  # the shared fixture (tests/fixtures/)

DATA = b"\x1f\x8b the work"


def _leave(old, new, user):
    RunnerLeave.objects.create(runner=old, to_runner=new, started_by=user)
    return runner_leave.drain(old.pk)


def _pack(s, **manifest):
    """The source packs what it was asked for, as its runner reports it."""
    h = SessionHandoff.objects.get(session=s)
    handoff.receive_part(h, part=0, parts=1, data=DATA)
    return handoff.record_capture(h, ok=True, error="", manifest={
        "branch": "feature/x", "head": "a" * 40, "untracked_files": ["notes.md"],
        "sha256": hashlib.sha256(DATA).hexdigest(), **manifest})


def _parked(ctx, **manifest):
    s = _session(ctx)
    _leave(ctx.old, ctx.new, ctx.user)
    h = _pack(s, **manifest)
    assert h.parked
    return s, h


def _write(s, user, text="what is next?"):
    s = type(s).objects.get(pk=s.pk)
    return send.send_message(session=s, text=text, user=user, client_id=uuid.uuid4().hex)[1]


def _turns(s):
    return Turn.objects.filter(chat_session=s)


def test_an_idle_chat_moves_without_a_turn_and_its_machine_is_free(ctx):
    s, h = _parked(ctx)
    assert _bound_to(s) == ctx.new.pk and not _turns(s).exists()
    assert claim.claim_next_turn(ctx.new) is None
    # Nothing was restored yet, but the work is held here: the old machine may close and go.
    assert [d["close"] for d in handoff.due_for(ctx.old)] == [True]
    handoff.record_close(h, ok=True, error="")
    assert runner_leave.report(RunnerLeave.objects.get(runner=ctx.old))["done"]
    # Nor does the chat read as still moving, or the move as one that went wrong.
    assert not staleness.is_transferring(RunnerBinding.objects.get(session=s))
    report = handoff_report.build(SessionHandoff.objects.all())
    assert report["capture"]["packed"] == 1 and report["problem_total"] == 0


def test_writing_in_it_puts_the_work_in_first_then_runs_the_message(ctx):
    s, h = _parked(ctx)
    msg = _write(s, ctx.user)
    h.refresh_from_db()
    first = claim.claim_next_turn(ctx.new)
    assert first.pk == h.turn_id and first.origin_ref["handoff"]["id"] == str(h.pk)
    assert "Your work came with it." in first.prompt and "a message has come in it" in first.prompt
    assert h.restore_status == SessionHandoff.PENDING
    close_turn(first, Turn.DONE, from_states=[Turn.CLAIMED])
    assert claim.claim_next_turn(ctx.new).pk == msg.pk
    # Once: the next message is an ordinary one.
    _write(s, ctx.user, "and then?")
    assert _turns(s).count() == 3


def test_a_resumable_conversation_is_resumed_when_it_wakes(ctx):
    s, h = _parked(ctx, transcript={"session_id": "t-task-1"})
    _write(s, ctx.user)
    h.refresh_from_db()
    assert h.resume_planned and h.turn.origin_ref["handoff"]["resume"]
    assert "a message has come in it" in h.turn.origin_ref["handoff"]["cold_prompt"]
    assert RunnerBinding.objects.get(session=s).transcript_id == "t-task-1"


def test_a_message_written_while_the_old_machine_packs_starts_it_as_soon_as_it_has(ctx):
    s = _session(ctx)
    _leave(ctx.old, ctx.new, ctx.user)
    msg = _write(s, ctx.user)
    assert claim.claim_next_turn(ctx.new) is None, "nothing runs before the work is in"
    h = _pack(s)
    assert not h.parked and claim.claim_next_turn(ctx.new).pk == h.turn_id != msg.pk


def test_a_message_that_slipped_past_is_held_until_the_clock_wakes_the_chat(ctx):
    s, h = _parked(ctx)
    msg = _turn(s)  # written without `enqueue_turn`: the race, or a requeue
    assert claim.claim_next_turn(ctx.new) is None
    handoff.settle_overdue()
    h.refresh_from_db()
    assert claim.claim_next_turn(ctx.new).pk == h.turn_id != msg.pk


def test_moved_again_before_anyone_wrote_it_keeps_the_same_saved_work(ctx):
    s, h = _parked(ctx)
    third = _runner("cloud-third", ctx.user, ctx.ws)
    _leave(ctx.new, third, ctx.user)
    h.refresh_from_db()
    assert _bound_to(s) == third.pk and h.parked and h.target_runner_id == third.pk
    assert SessionHandoff.objects.filter(session=s).count() == 1 and not _turns(s).exists()
    assert runner_leave.owes(ctx.new) == (0, [])
    _write(s, ctx.user)
    assert claim.claim_next_turn(third).origin_ref["handoff"]["id"] == str(h.pk)


def test_woken_onto_a_machine_that_never_started_it_the_work_goes_on(ctx):
    s, h = _parked(ctx)
    msg = _write(s, ctx.user)
    h.refresh_from_db()
    stale = h.turn
    third = _runner("cloud-third", ctx.user, ctx.ws)
    placement.move_queued_turns(session=type(s).objects.get(pk=s.pk), placement=str(third.pk), user=ctx.user)
    stale.refresh_from_db()
    assert stale.status == Turn.CANCELLED
    first = claim.claim_next_turn(third)
    assert first.pk not in (stale.pk, msg.pk) and first.origin_ref["handoff"]["id"] == str(h.pk)
    close_turn(first, Turn.DONE, from_states=[Turn.CLAIMED])
    assert claim.claim_next_turn(third).pk == msg.pk


def test_a_move_a_person_asks_for_starts_a_parked_chat(ctx):
    s, h = _parked(ctx)
    third = _runner("cloud-third", ctx.user, ctx.ws)
    placement.transfer_session(session=type(s).objects.get(pk=s.pk), placement=str(third.pk),
                               brief="look at the deck", user=ctx.user)
    first = claim.claim_next_turn(third)
    assert "look at the deck" in first.prompt and first.origin_ref["handoff"]["id"] == str(h.pk)


def _age(days, **handoff_fields):
    """As if the work was packed (and `handoff_fields` stamped) `days` ago; then the clock runs."""
    then = timezone.now() - dt.timedelta(days=days)
    HandoffArchive.objects.update(created_at=then)
    SessionHandoff.objects.update(**{k: then for k in handoff_fields})
    handoff.settle_overdue()
    return HandoffArchive.objects.exists()


def test_saved_work_has_no_time_limit_and_its_person_is_told_once_the_chat_is_closed(ctx):
    s, h = _parked(ctx)
    assert _age(400, parked_at=1, settled_at=1)
    assert not list(closed_work.saved(ctx.user)), "still open: it is in their list as it is"
    type(s).objects.filter(pk=s.pk).update(status=type(s).ARCHIVED)
    assert list(closed_work.saved(ctx.user)) == [h]
    SessionHandoff.objects.update(close_forced=True)     # its person gave it up
    assert not _age(8)


def test_a_snapshot_with_nothing_of_its_own_goes_after_a_week_and_the_agent_is_told(ctx):
    s, h = _parked(ctx, untracked_files=[])
    assert _age(6, parked_at=1, settled_at=1) and not _age(8, parked_at=1, settled_at=1)
    _write(s, ctx.user)
    h.refresh_from_db()
    assert "NO SNAPSHOT" in h.turn.prompt and "no unpushed work was in it" in h.turn.prompt
    assert "handoff" not in h.turn.origin_ref


@pytest.mark.parametrize("held", [
    {}, {"local_commits": 0, "files": {}, "clones": []}, {"local_commits": 2}, {"staged_files": ["a"]},
    {"unstaged_files": ["a"]}, {"files": {"a": {}}}, {"clones": [{"path": "/x"}]}, {"held": ["ada/x"]}])
def test_the_rule_in_the_database_is_own_work(ctx, held):
    _parked(ctx, untracked_files=[], **held)
    assert SessionHandoff.objects.filter(handoff.undecided_q()).exists() is handoff.own_work(held)


def test_a_snapshot_that_did_not_unpack_where_it_was_packed_keeps_its_machine_until_it_is_back(ctx):
    s = _session(ctx)
    _leave(ctx.old, ctx.new, ctx.user)
    assert [d["prove"] for d in handoff.due_for(ctx.old)] == [True]
    h = _pack(s, proof={"ok": False, "why": "its own folder: git status"})
    assert h.parked and h.close_status == SessionHandoff.KEPT and "git status" in h.close_error
    assert runner_leave.owes(ctx.old)[1] and not handoff.due_for(ctx.old)
    _write(s, ctx.user)
    h.refresh_from_db()
    handoff.record_restore(h, {"ok": True, "restored": True})
    assert [d["close"] for d in handoff.due_for(ctx.old)] == [True]


@pytest.mark.parametrize("manifest", [
    {"proof": {"ok": True, "why": ""}}, {"untracked_files": [], "proof": {"ok": False, "why": "x"}}])
def test_a_proven_snapshot_or_one_with_nothing_to_lose_lets_the_machine_go(ctx, manifest):
    _parked(ctx, **manifest)
    assert [d["close"] for d in handoff.due_for(ctx.old)] == [True]


def test_a_restore_that_has_just_begun_keeps_its_work_and_a_verified_one_lets_it_go(ctx):
    s, h = _parked(ctx)
    _write(s, ctx.user)
    assert _age(8), "woken today: its restore may still fail"
    h.refresh_from_db()
    handoff.record_restore(h, {"ok": True, "restored": True})
    assert _age(0) and not _age(2, restored_at=1)


def test_a_pack_that_failed_still_wakes_nobody_and_keeps_the_old_task(ctx):
    s = _session(ctx)
    _leave(ctx.old, ctx.new, ctx.user)
    h = handoff.record_capture(SessionHandoff.objects.get(session=s), ok=False, manifest=None,
                               error="too big")
    assert h.parked and h.close_status == SessionHandoff.KEPT and not _turns(s).exists()
    _write(s, ctx.user)
    h.refresh_from_db()
    assert "NO SNAPSHOT" in h.turn.prompt and "too big" in h.turn.prompt


def test_a_message_to_a_chat_parked_on_a_box_retired_for_good_is_not_held(ctx):
    s, h = _parked(ctx)
    Runner.objects.filter(pk=ctx.new.pk).update(status=Runner.RETIRED)
    msg, _ = services.enqueue_turn(session=type(s).objects.get(pk=s.pk), idempotency_key="m",
                                   origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                                   enqueued_by=ctx.user)
    h.refresh_from_db()
    assert not h.parked and h.turn is None
    assert HandoffArchive.objects.filter(handoff=h).exists(), "still there to restore on demand"
    assert _turns(s).get().pk == msg.pk


def test_undecided_work_is_held_and_lets_its_machine_go_only_when_proven(ctx):
    _parked(ctx)
    SessionHandoff.objects.update(close_status=SessionHandoff.KEPT, quiet=False)
    assert _age(90, settled_at=None) and not runner_leave.owes(ctx.old)[1]
    h = SessionHandoff.objects.get()
    h.manifest["proof"] = {"ok": False, "why": "x"}
    h.save()
    assert runner_leave.owes(ctx.old)[1]


@pytest.mark.parametrize(("ref", "wakes"), [({}, False), ({"thread_key": "agent-run"}, False), ({"thread_key": "alarm"}, True), ({"thread_id": "m1"}, True)])
def test_a_one_off_agent_chat_moves_quietly_and_a_thread_that_goes_on_does_not(ctx, ref, wakes):
    """A dispatched task's chat has no later turn but a message in it. A mail thread's next turn
    never touches the chat itself, so nothing would put its saved work in."""
    s = _session(ctx)
    Turn.objects.create(workspace=ctx.ws, project="p", canopy_session=s, status=Turn.DONE, origin_ref=ref,
                        origin=Turn.ORIGIN_API, idempotency_key="agent-run")
    _leave(ctx.old, ctx.new, ctx.user)
    assert _pack(s).parked is not wakes
    assert _turns(s).exists() is wakes


@pytest.mark.parametrize("when", ["parked", "packing"])
def test_a_moved_chat_does_not_report_its_unfinished_work_ahead_of_the_message_that_starts_it(ctx, when):
    """It listed the work, waited, and listed it again when the message reached it."""
    if when == "parked":
        s, h = _parked(ctx, transcript={"session_id": "t-task-1"})
        _write(s, ctx.user)
    else:
        s = _session(ctx)
        _leave(ctx.old, ctx.new, ctx.user)
        _write(s, ctx.user)
        h = _pack(s, transcript={"session_id": "t-task-1"})
    h.refresh_from_db()
    for prompt in (h.turn.prompt, h.turn.origin_ref["handoff"]["cold_prompt"]):
        assert handoff.MESSAGE_FIRST_NOTE in prompt and handoff.UNFINISHED_NOTE not in prompt


def test_a_parked_chat_canopy_itself_wakes_is_not_told_that_somebody_wrote(ctx):
    """It held a deploy back for a person's message that was canopy saying its wait was over."""
    s, h = _parked(ctx)
    newest = _write(s, ctx.user, text="Automatic message from canopy: the wait you set here is over.")
    h.refresh_from_db()
    assert newest.pk != h.turn.pk and handoff.WOKEN_NOTE in h.turn.prompt
    assert "someone has written" not in h.turn.prompt and "or from canopy itself" in h.turn.prompt


def test_a_moved_chat_no_message_waits_in_still_says_what_is_unfinished(ctx):
    s = _session(ctx)
    Turn.objects.create(workspace=ctx.ws, project="p", canopy_session=s, status=Turn.DONE,
                        origin_ref={"thread_key": "t1"}, origin=Turn.ORIGIN_API, idempotency_key="agent-run")
    _leave(ctx.old, ctx.new, ctx.user)
    prompt = _pack(s).turn.prompt
    assert handoff.UNFINISHED_NOTE in prompt and handoff.MESSAGE_FIRST_NOTE not in prompt


def test_a_woken_agents_line_with_nobody_writing_says_what_the_chat_waited_for(ctx):
    """It said "nothing changed", as it was told to, and the owner then had to ask where the work stood."""
    s = _session(ctx)
    Turn.objects.create(workspace=ctx.ws, project="p", canopy_session=s, status=Turn.DONE,
                        origin_ref={"thread_key": "t1"}, origin=Turn.ORIGIN_API, idempotency_key="agent-run")
    _leave(ctx.old, ctx.new, ctx.user)
    prompt = _pack(s).turn.prompt
    assert handoff.WHERE_IT_STANDS in prompt and "nothing changed.\"" not in prompt
    assert "Only when something is wrong or unfinished" in prompt


def test_with_a_message_waiting_the_line_leaves_where_things_stand_to_its_answer(ctx):
    s, h = _parked(ctx)
    _write(s, ctx.user)
    h.refresh_from_db()
    assert handoff.PICKED_UP in h.turn.prompt and handoff.WHERE_IT_STANDS not in h.turn.prompt


def test_a_run_that_was_cut_off_still_says_how_far_it_got_before_the_message(ctx):
    """Its brief asks for that (`carry_on.WROTE_BRIEF`): nobody has been told yet."""
    s, h = _parked(ctx)
    SessionHandoff.objects.filter(pk=h.pk).update(brief=carry_on.WROTE_BRIEF)
    _write(s, ctx.user)
    h.refresh_from_db()
    assert "how far it got" in h.turn.prompt and handoff.MESSAGE_FIRST_NOTE not in h.turn.prompt


def test_a_message_the_starting_hand_over_cannot_take_runs_right_after_it(ctx):
    """A cloud box refuses a message for a turn that has no session yet: the message is never held or lost, and
    the hand-over is told not to wait for it."""
    ctx.new.capabilities = {**ctx.new.capabilities, "midturn": 1}
    ctx.new.save(update_fields=["capabilities"])
    s, h = _parked(ctx)
    msg = _write(s, ctx.user)
    first, rider = claim.claim_next_turn(ctx.new), claim.claim_next_turn(ctx.new)
    assert (rider.pk, rider.rides_turn_id) == (msg.pk, first.pk)
    assert "If it is not here when you have checked, end your turn" in first.prompt
    services.finish_turn(rider, status=Turn.FAILED, result_note="not delivered mid-turn")
    assert claim.claim_next_turn(ctx.new) is None
    close_turn(first, Turn.DONE, from_states=[Turn.CLAIMED])
    again = claim.claim_next_turn(ctx.new)
    assert (again.pk, again.rides_turn_id) == (msg.pk, None)


def _helper_at_work(s, *, answer="Async agent launched", age=1, **kw):
    now = timezone.now()
    RunnerBinding.objects.filter(session=s).update(subagents=[{
        "tool_use_id": "h", "agent_id": "ag", "description": "Audit the docs", "state": "running", "background": True,
        "started_at": (now - dt.timedelta(hours=1)).isoformat(),
        "updated_at": (now - dt.timedelta(minutes=age)).isoformat(), **kw}])
    Message.objects.create(session=s, turn_index=1, role=Message.TOOL_USE, content={"id": "h", "name": "Agent"})
    Message.objects.create(session=s, turn_index=2, role=Message.TOOL_RESULT, content={"tool_use_id": "h"}, plaintext=answer)


def _told(ctx, s):
    _leave(ctx.old, ctx.new, ctx.user)
    _pack(s)
    _write(s, ctx.user)
    return SessionHandoff.objects.get(session=s).turn.prompt


def test_an_idle_chat_is_told_which_helper_the_move_stopped(ctx):
    s = _session(ctx)
    _helper_at_work(s)
    said = _told(ctx, s)
    assert "- a subagent: Audit the docs" in said and carry_on.IDLE_HELPERS in said
    assert "Audit the docs" not in said.split("\n\n")[0], "the person's one line is as it was"


@pytest.mark.parametrize("why", ["done", "refused", "quiet for long", "no call known", "stopped by a person",
                                 "interrupted", "halted", "moved before"])
def test_an_idle_chat_is_told_of_no_helper_the_move_may_not_have_stopped(ctx, why):
    s = _session(ctx)
    _helper_at_work(s, **{"done": {"state": "done"}, "quiet for long": {"age": 45},
                          "refused": {"answer": f"The user {carry_on.REFUSED}"}}.get(why, {}))
    if why == "no call known":
        Message.objects.filter(session=s).delete()
    elif why == "stopped by a person":
        lifecycle.record(lifecycle.STOP_REQUESTED, s, by=ctx.user, route="session")
    elif why == "interrupted":
        Message.objects.create(session=s, turn_index=3, role=Message.USER, plaintext="[Request interrupted by user]")
    elif why == "halted":
        Message.objects.create(session=s, turn_index=3, role=Message.TOOL_USE,
                               content={"id": "t", "name": "TaskStop", "input": {"task_id": "ag"}})
    elif why == "moved before":
        past = SessionHandoff.objects.create(session=s, source_runner=ctx.new, target_runner=ctx.old,
                                             settled_at=timezone.now(), close_status="closed")
        _leave(ctx.old, ctx.new, ctx.user)
        h = SessionHandoff.objects.exclude(pk=past.pk).get(session=s)
        assert carry_on.idle_helpers(h) == ""
        return
    said = _told(ctx, s)
    assert carry_on.IDLE_HELPERS not in said and "Audit the docs" not in said
