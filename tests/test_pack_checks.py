"""A run is stopped, to move its session, only once its files could be packed whole
(`canopy_sessions/pack_checks.py`), and what stopped with it is told to the run that goes on."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.canopy_sessions import carry_on, handoff, handoff_report, runner_leave
from apps.canopy_sessions.models import Message, RunnerBinding, SessionHandoff
from apps.harness import services
from apps.harness.models import Runner, RunnerLeave, Turn, TurnEvent

from .fixtures.runner_leave import _bound_to, _session, _turn, ctx  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = ctx


@pytest.fixture
def late(ctx):  # noqa: F811
    """A run still going on a leaving machine that answers checks, past the time limit."""
    services.heartbeat(ctx.old, active_turn_ids=[], pack_check=1)
    ctx.s = _session(ctx)
    ctx.run = _turn(ctx.s, status=Turn.RUNNING, claimed_by=ctx.old, claimed_at=timezone.now())
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user,
                               deadline=timezone.now() - dt.timedelta(seconds=1))
    runner_leave.tick()
    return ctx


def _stopped(late) -> int:
    return late.run.events.filter(kind="cancel_requested").count()


def _asked(late) -> list:
    r = late.c.get(f"/api/harness/runners/{late.old.id}/handoffs")
    return [x for x in r.json()["handoffs"] if x["check"]]


def _answer(late, ok, why="", capture=None) -> bool:
    r = late.c.post(f"/api/harness/runners/{late.old.id}/pack-checks", content_type="application/json",
                    data={"session_id": str(late.s.pk), "ok": ok, "why": why})
    assert r.status_code == 200, r.content
    return r.json()["recorded"]


def _why(late) -> str:
    return runner_leave.report(RunnerLeave.objects.get(runner=late.old))["sessions"][0]["why"]


def _age(late, **ago):
    leave = RunnerLeave.objects.get(runner=late.old)
    for key, minutes in ago.items():
        leave.checks[str(late.s.pk)][key] = (timezone.now() - dt.timedelta(minutes=minutes)).isoformat()
    leave.save()


def test_a_run_goes_on_until_the_machine_says_its_files_can_be_moved(late):
    version = Runner.objects.get(pk=late.old.pk).sync_version
    assert version > late.old.sync_version, "the machine is told to look"
    assert _stopped(late) == 0 and "checking" in _why(late)
    [item] = _asked(late)
    assert (item["session_id"], item["session_key"]) == (str(late.s.pk), "task-1")
    assert not item["capture"] and not item["close"]
    assert _answer(late, True) and _stopped(late) == 1, "stopped as soon as it said yes"
    assert _asked(late) == [] and not _answer(late, True)


def test_work_that_would_not_survive_the_move_is_left_to_finish(late):
    _answer(late, False, "the work is 30.0 MB packed, over the 24.0 MB cap")
    runner_leave.tick()
    assert _stopped(late) == 0 and _bound_to(late.s) == late.old.id
    assert "30.0 MB" in _why(late) and "its run goes on" in _why(late)
    _age(late, answered_at=11)
    runner_leave.tick()
    assert len(_asked(late)) == 1, "asked again: it may fit by now"
    _answer(late, True)
    assert _stopped(late) == 1


def test_a_machine_that_never_answers_is_asked_twice_then_stopped_as_before(late):
    for _ in range(2):
        assert _stopped(late) == 0
        _age(late, asked_at=4)
        runner_leave.tick()
    assert _stopped(late) == 1


def test_an_older_runner_is_not_asked(late):
    services.heartbeat(late.old, active_turn_ids=[])
    RunnerLeave.objects.filter(runner=late.old).update(checks={})
    runner_leave.tick()
    assert _asked(late) == [] and _stopped(late) == 1


def test_only_the_machine_asked_can_answer(late):
    r = late.c.post(f"/api/harness/runners/{late.new.id}/pack-checks", content_type="application/json",
                    data={"session_id": str(late.s.pk), "ok": True})
    assert r.json() == {"recorded": False} and _stopped(late) == 0


# --- what the run that goes on is told ----------------------------------------------------

def _step(turn, sid, name, given, end=None):
    seq = turn.events.count() + 1
    TurnEvent.objects.create(turn=turn, seq=1000 + seq, kind="tool_start",
                             payload={"id": sid, "name": name, "input": given})
    if end is not None:
        TurnEvent.objects.create(turn=turn, seq=1001 + seq, kind="tool_end", payload={"tool_use_id": sid, **end})


def test_the_run_that_goes_on_is_told_what_stopped_and_that_nobody_refused(late):
    no = {"is_error": True, "content": "The user doesn't want to proceed with this tool use. The tool use was rejected"}
    _step(late.run, "a", "Read", {"file_path": "/x/done.py"}, {"content": "ok"})
    _step(late.run, "b", "Bash", {"command": "sleep 900", "description": "Wait for the build",
                                  "run_in_background": True}, {"content": "started"})
    _step(late.run, "r", "Bash", {"command": "rm -r old"}, no)   # a person's own no, before the stop
    _step(late.run, "c", "Bash", {"command": "pytest -q tests"})
    _stop_asked(late.run)
    TurnEvent.objects.create(turn=late.run, seq=2001, kind="tool_end", payload={"tool_use_id": "c", **no})
    _step(late.run, "d", "Agent", {"description": "Audit the docs"})
    RunnerBinding.objects.filter(session=late.s).update(subagents=[
        {"tool_use_id": "d", "description": "Audit the docs", "state": "running"},
        {"tool_use_id": "e", "description": "Finished", "state": "done"}])
    assert carry_on.under_way(late.run) == [
        "a subagent: Audit the docs", "the step Bash: pytest -q tests", "in the background, Bash: Wait for the build"]
    said = carry_on.brief(source="old", turn=late.run, question=None)
    assert "no person refused those" in said and "- the step Bash: pytest -q tests" in said and "done.py" not in said
    assert "rm -r old" not in said and carry_on.SOME_REFUSED in said
    assert "You may start it again, a subagent too" in said


CUT = ("The user doesn't want to proceed with this tool use. STOP what you are doing and wait for the user. "
       "Correction to the text above: this call was stopped while running, not refused before it ran.")


def _stop_asked(turn):
    TurnEvent.objects.create(turn=turn, seq=2000, kind="cancel_requested", payload={"for": services.FOR_MOVE})


def _no(text="The user doesn't want to proceed with this tool use. The tool use was rejected"):
    return {"is_error": True, "content": text}


@pytest.mark.parametrize("end", [None, _no(CUT)], ids=["no answer came", "answered as refused"])
def test_a_run_that_goes_on_after_a_fault_is_told_what_was_cut(late, end):
    _step(late.run, "a", "Agent", {"description": "Audit\n the docs", "prompt": "secret words"}, end)
    Turn.objects.filter(pk=late.run.pk).update(status=Turn.FAILED)
    late.run.refresh_from_db()
    for capped in (False, True):
        late.run.idempotency_key = f"k{capped}"
        said = carry_on.after_cut_off(late.s, late.run, ref={}, capped=capped).prompt
        assert "- the step Agent: Audit the docs\n" in said and carry_on.NOT_A_REFUSAL in said
        assert "secret words" not in said
        Turn.objects.filter(chat_session=late.s).exclude(pk=late.run.pk).delete()


def test_a_fault_that_cut_nothing_adds_nothing_and_a_persons_no_stays_one(late):
    _step(late.run, "a", "Read", {"file_path": "/x/done.py"}, {"content": "ok"})
    Turn.objects.filter(pk=late.run.pk).update(status=Turn.FAILED)
    late.run.refresh_from_db()
    assert carry_on.what_was_cut(late.run) == "" == carry_on.what_was_cut(None)
    _step(late.run, "b", "Bash", {"command": "git push"}, _no())
    assert carry_on.what_was_cut(late.run) == "", "a person's no before the fault"
    # Esc in the terminal reads as a step stopped while running; only a run that failed was cut off.
    _step(late.run, "c", "Bash", {"command": "make"}, _no(CUT))
    assert "git push" not in carry_on.what_was_cut(late.run) and "make" in carry_on.what_was_cut(late.run)
    late.run.status = Turn.DONE
    assert carry_on.what_was_cut(late.run) == ""


def test_a_stop_says_it_was_no_refusal_even_before_the_last_rows_came(late):
    _stop_asked(late.run)
    said = carry_on.brief(source="old", turn=late.run, question=None)
    assert carry_on.NOT_A_REFUSAL in said and "under way" not in said and carry_on.SOME_REFUSED not in said
    assert carry_on.NOT_A_REFUSAL in carry_on.brief(source="old", turn=late.run, question="Send it?")


def _helper(sid, **kw):
    at = timezone.now()
    return {"tool_use_id": sid, "agent_id": f"ag-{sid}", "description": f"Helper {sid}", "state": "running",
            "background": False, "started_at": (at - dt.timedelta(minutes=5)).isoformat(), "updated_at": at.isoformat(), **kw}


def test_a_helper_is_named_only_when_the_stop_ended_it(late):
    """Its file never records a stop, so one a person ended reads "running" for good."""
    RunnerBinding.objects.filter(session=late.s).update(subagents=[
        _helper("earlier"), _helper("refused"), _helper("answered"), _helper("cut"),
        _helper("bg", background=True), _helper("halted", background=True)])
    _step(late.run, "refused", "Agent", {"description": "Helper refused"}, _no(CUT))
    _step(late.run, "answered", "Agent", {"description": "Helper answered"}, {"content": "the report"})
    _step(late.run, "bg", "Agent", {"description": "Helper bg"}, {"content": "Async agent launched"})
    _step(late.run, "halted", "Agent", {"description": "Helper halted"}, {"content": "Async agent launched"})
    _step(late.run, "t", "TaskStop", {"task_id": "ag-halted"}, {"content": "stopped"})
    _step(late.run, "cut", "Agent", {"description": "Helper cut"})
    _stop_asked(late.run)
    assert carry_on.under_way(late.run) == ["a subagent: Helper bg", "a subagent: Helper cut"]
    Message.objects.create(session=late.s, turn_index=1, role=Message.USER, plaintext="[Request interrupted by user]")
    TurnEvent.objects.filter(turn=late.run, kind="cancel_requested").update(ts=timezone.now())
    assert carry_on.under_way(late.run) == ["a subagent: Helper cut"], "somebody may have stopped the other"


def test_a_step_a_person_refused_beside_one_a_fault_cut_is_not_named(late):
    _step(late.run, "a", "Bash", {"command": "make"})
    _step(late.run, "b", "Bash", {"command": "git push --force"})
    for n, (sid, end) in enumerate([("b", _no()), ("a", _no(CUT))]):
        TurnEvent.objects.create(turn=late.run, seq=3000 + n, kind="tool_end", payload={"tool_use_id": sid, **end})
    late.run.status = Turn.FAILED
    said = carry_on.what_was_cut(late.run)
    assert "- the step Bash: make" in said and "git push" not in said
    assert carry_on.SOME_REFUSED in said and carry_on.NOT_A_REFUSAL not in said


def test_a_few_are_named_the_cut_ones_first(late):
    for n in range(9):
        _step(late.run, f"b{n}", "Bash", {"command": f"job {n}", "run_in_background": True}, {"content": "started"})
    _step(late.run, "c", "Agent", {"description": "Audit"})
    said = carry_on.what_was_cut(late.run)
    lines = [x for x in said.splitlines() if x.startswith("- ")]
    assert lines[:2] == ["- the step Agent: Audit", "- in the background, Bash: job 8"]
    assert len(lines) == carry_on.MAX_UNDER_WAY + 1 and lines[-1] == "- and 4 more"


def test_a_laptops_run_is_read_from_its_transcript_rows(late):
    for n, (role, content, text) in enumerate([
            (Message.TOOL_USE, {"id": "a", "name": "Read", "input": {"file_path": "/x"}}, ""),
            (Message.TOOL_RESULT, {"tool_use_id": "a"}, "ok"),
            (Message.TOOL_USE, {"id": "b", "name": "Agent", "input": {"description": "Audit"}}, "")]):
        Message.objects.create(session=late.s, turn_index=n + 1, role=role, content=content, plaintext=text)
    assert carry_on.under_way(late.run) == ["the step Agent: Audit"]
    _stop_asked(late.run)
    Message.objects.create(session=late.s, turn_index=9, role=Message.TOOL_RESULT, plaintext=CUT,
                           content={"tool_use_id": "b", "is_error": True})
    assert carry_on.under_way(late.run) == ["the step Agent: Audit"]
    assert carry_on.SOME_REFUSED not in carry_on.what_was_cut(late.run)


# --- files are waited for when nobody waits for the move ------------------------------------

@pytest.mark.parametrize(("over", "minutes", "waits"), [
    ({"quiet": True}, 5, True), ({"carry_on": True}, 5, True), ({}, 5, False), ({"quiet": True}, 16, False)])
def test_a_move_nobody_waits_for_gives_the_old_machine_longer(ctx, over, minutes, waits):  # noqa: F811
    s = _session(ctx)
    h = SessionHandoff.objects.create(session=s, source_runner=ctx.old, target_runner=ctx.new, source_session_key="k",
                                      deadline=timezone.now() + handoff.CAPTURE_WAIT, **over)
    now = timezone.now() + dt.timedelta(minutes=minutes)
    Runner.objects.filter(pk=ctx.old.pk).update(last_heartbeat_at=timezone.now())
    handoff.settle_overdue(now=now)
    h.refresh_from_db()
    assert (h.capture_status == SessionHandoff.PENDING and h.settled_at is None) is waits


# --- how many in a row lost nothing ---------------------------------------------------------

def test_the_report_counts_stopped_runs_that_lost_nothing(ctx):  # noqa: F811
    def moved(ago, manifest=None, **kw):
        h = SessionHandoff.objects.create(**{
            "session": _session(ctx, key=f"t{ago}"), "source_runner": ctx.old, "target_runner": ctx.new,
            "carry_on": True, "capture_status": "captured", "restore_status": "restored",
            "manifest": {"scratch": {"files": {}, "left": [], "left_count": 0}} if manifest is None else manifest,
            "settled_at": timezone.now(), "parked_at": timezone.now(), "close_status": "closed", **kw})
        SessionHandoff.objects.filter(pk=h.pk).update(created_at=timezone.now() - dt.timedelta(minutes=ago))

    moved(1)
    moved(2, capture_status="nothing", restore_status="")
    moved(3, restore_status="pending", close_status="pending")   # still under way: says nothing yet
    moved(4, {"scratch": {"files": {}, "left": [{}], "left_count": 1}})
    moved(5)
    moved(7, {})                                                  # an older runner: nobody looked
    moved(6, carry_on=False, restore_status="failed")
    out = handoff_report.build(SessionHandoff.objects.all())["stopped"]
    assert (out["total"], out["whole"], out["whole_in_a_row"]) == (5, 3, 2)
    assert out["trusted_after"] == handoff_report.TRUSTED_AFTER
