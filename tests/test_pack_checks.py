"""A run is stopped, to move its session, only once its files could be packed whole
(`canopy_sessions/pack_checks.py`), and what stopped with it is told to the run that goes on."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.canopy_sessions import carry_on, handoff, handoff_report, runner_leave, transcript_ingest, transcript_read
from apps.canopy_sessions.models import RunnerBinding, SessionHandoff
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
    said = carry_on.brief(source="old", turn=late.run, question=None)
    under_way, background = said.split("The run had started this in the background")
    assert "- a subagent: Audit the docs\n- the step Bash: pytest -q tests" in under_way
    assert "Wait for the build" in background and "Wait for the build" not in under_way
    assert "done.py" not in said and "rm -r old" not in said
    assert "no person refused those" in said and "it stays refused" in said
    assert "You may start them again, a subagent too" in said


CUT = ("The user doesn't want to proceed with this tool use. STOP what you are doing and wait for the user. "
       "Correction to the text above: this call was stopped while running, not refused before it ran.")


def _stop_asked(turn):
    TurnEvent.objects.create(turn=turn, seq=2000, kind="cancel_requested", payload={"for": services.FOR_MOVE})


def _no(text="The user doesn't want to proceed with this tool use. The tool use was rejected"):
    return {"is_error": True, "content": text}


def _named(turn) -> tuple[list, str]:
    """(what the brief says the stop ended, the rest of it)."""
    said = carry_on.brief(source="old", turn=turn, question=None)
    claim, _, rest = said.partition("This was under way when it stopped")[2].partition("The run had started this")
    return [x[2:] for x in claim.splitlines() if x.startswith("- ")], rest


def _failed(turn):
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED)
    turn.refresh_from_db()


def test_a_run_that_goes_on_after_a_fault_is_told_how_many_steps_it_cut(late):
    _step(late.run, "a", "Agent", {"description": "Audit the docs", "prompt": "secret words"})
    _step(late.run, "b", "Bash", {"command": "make"}, _no(CUT))   # Esc, as the CLI writes it
    _failed(late.run)
    for capped in (False, True):
        said = carry_on.after_cut_off(late.s, late.run, ref={}, capped=capped).prompt
        assert "1 of its steps had no answer" in said and "You may start them again, a subagent too" in said
        # The prompt is a line of the chat, and a widget's reader gets no tool rows.
        transcript_ingest.record_transcript(late.s, [{"index": 50 + capped, "role": "user", "text": said}])
        rows = list(late.s.messages.filter(turn_index__gte=50))
        shown = " ".join(m.plaintext for m in transcript_read.readable_window(
            late.s, rows, chat_surface=True, widget=True))
        assert "had no answer" in shown
        assert not any(x in shown for x in ("Audit the docs", "secret words", "make"))
        Turn.objects.filter(chat_session=late.s).exclude(pk=late.run.pk).delete()


@pytest.mark.parametrize("end", [_no(), _no(CUT), {"content": "ok"},
                                 _no("The user doesn't want to take this action right now. STOP")])
def test_a_fault_claims_nothing_that_was_answered(late, end):
    _step(late.run, "a", "Bash", {"command": "git push --force"}, end)
    _failed(late.run)
    assert carry_on.what_was_cut(late.run) == "" == carry_on.what_was_cut(None)


def test_a_stop_says_it_was_no_refusal_even_before_the_last_rows_came(late):
    _stop_asked(late.run)
    said = carry_on.brief(source="old", turn=late.run, question=None)
    assert carry_on.NOT_A_REFUSAL in said and "under way" not in said
    assert carry_on.NOT_A_REFUSAL in carry_on.brief(source="old", turn=late.run, question="Send it?")


@pytest.mark.parametrize("words", [
    "The user doesn't want to take this action right now. STOP what you are doing",
    "Permission to use Bash with command git push has been denied.", _no()["content"], CUT])
def test_a_persons_own_no_before_the_stop_is_never_called_canopys(late, words):
    _step(late.run, "a", "Bash", {"command": "git push --force", "run_in_background": True}, _no(words))
    _stop_asked(late.run)
    said = carry_on.brief(source="old", turn=late.run, question=None)
    assert "git push" not in said and "it stays refused" in said and carry_on.NOT_A_REFUSAL not in said


def test_a_hook_that_refused_a_background_command_started_nothing(late):
    _step(late.run, "a", "Bash", {"command": "sleep 900", "run_in_background": True}, _no("PreToolUse:Bash hook error: no"))
    _stop_asked(late.run)
    assert "sleep 900" not in carry_on.brief(source="old", turn=late.run, question=None)


@pytest.mark.parametrize(("name", "key"), [("TaskStop", "task_id"), ("TaskStop", "shell_id"), ("KillShell", "shell_id")])
@pytest.mark.parametrize("blocks", [False, True])
def test_what_the_run_itself_stopped_in_the_background_is_left_out(late, name, key, blocks):
    for sid in ("b1x", "b2x"):
        said = f"Command running in background with ID: {sid}. Output is being written to: /tmp/o"
        _step(late.run, sid, "Bash", {"command": f"job {sid}", "run_in_background": True},
              {"content": [{"type": "text", "text": said}] if blocks else said})
    _step(late.run, "t", name, {key: "b1x"}, {"content": "stopped"})
    claimed, rest = _named(late.run)
    assert not claimed and "job b1x" not in rest
    assert "job b2x" in carry_on.brief(source="old", turn=late.run, question=None)


def test_a_helper_is_called_canopys_stop_only_when_its_call_was_cut(late):
    """Its file never records a stop, so one a person ended reads "running" for good."""
    RunnerBinding.objects.filter(session=late.s).update(subagents=[
        {"tool_use_id": x, "agent_id": f"ag-{x}", "description": f"Helper {x}", "state": "running",
         "background": x in ("bg", "halted")} for x in ("earlier", "refused", "answered", "cut", "bg", "halted")])
    _step(late.run, "refused", "Agent", {"description": "Helper refused"}, _no(CUT))
    _step(late.run, "answered", "Agent", {"description": "Helper answered"}, {"content": "the report"})
    _step(late.run, "bg", "Agent", {"description": "Helper bg"}, {"content": "Async agent launched"})
    _step(late.run, "halted", "Agent", {"description": "Helper halted"}, {"content": "Async agent launched"})
    _step(late.run, "t", "TaskStop", {"task_id": "ag-halted"}, {"content": "stopped"})
    _step(late.run, "cut", "Agent", {"description": "Helper cut"})
    _stop_asked(late.run)
    claimed, rest = _named(late.run)
    assert claimed == ["a subagent: Helper cut"]
    assert "Helper bg" in rest and "Canopy cannot tell" in carry_on.brief(source="old", turn=late.run, question=None)
    assert not any(f"Helper {x}" in rest for x in ("earlier", "refused", "answered", "halted"))


def test_a_few_are_named(late):
    for n in range(9):
        _step(late.run, f"c{n}", "Read", {"file_path": f"/x/{n}"})
    _step(late.run, "h", "Agent", {"description": "Audit"})
    claimed, _rest = _named(late.run)
    assert claimed[0] == "a subagent: Audit" and len(claimed) == carry_on.MAX_UNDER_WAY + 1
    assert claimed[-1] == "and 4 more"


def test_a_laptops_run_is_counted_from_its_transcript_rows_and_never_named(late):
    def rows(*more):
        transcript_ingest.record_transcript(late.s, [
            {"index": n, "role": role, "text": text, "content": content} for n, role, content, text in more])

    rows((1, "tool_use", {"id": "a", "name": "Read", "input": {"file_path": "/x"}}, ""),
         (2, "tool_result", {"tool_use_id": "a"}, "ok"),
         (3, "tool_use", {"id": "b", "name": "Agent", "input": {"description": "Audit"}}, ""))
    assert "1 of its steps had no answer" in carry_on.what_was_cut(late.run)
    _stop_asked(late.run)
    rows((9, "tool_result", {"tool_use_id": "b", "is_error": True}, CUT))
    assert carry_on.what_was_cut(late.run) == "", "answered: after a fault nobody can tell whose stop it was"
    said = carry_on.what_was_cut(late.run, stopped=True)
    assert carry_on.NOT_A_REFUSAL in said and "You may start" in said
    assert "Audit" not in said + carry_on.brief(source="old", turn=late.run, question=None)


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
