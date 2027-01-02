"""A laptop that pauses itself at its Claude usage cap moves off it what the pause holds
up (`apps/canopy_sessions/cap_pause.py`), instead of leaving it stuck until the reset.

A session with a message queued, or whose run the cap cut short, moves to a runner its
owner administers and says why; an idle one stays; one that cannot move stays with the
reason the banner shows. A person's own pause and a cloud box's cap move nothing.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import cap_pause, control, handoff, person_wrote, session_row
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionHandoff, SessionParticipant
from apps.canopy_sessions import transcript_ingest
from apps.contacts.models import Contact
from apps.harness import runner_requirements as rr
from apps.harness import initiator as who
from apps.harness import services
from apps.harness.models import Runner, Turn
from apps.harness.runners import LAPTOP_CAP_PAUSE_PREFIX
from apps.harness.testing import enrolled
from apps.workspaces.models import WorkspaceMembership

from .fixtures.runner_leave import CAPS, _bound_to, ctx  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = (ctx,)

CAP_NOTE = f"{LAPTOP_CAP_PAUSE_PREFIX} — resumes 2026-12-21T23:00Z: You've hit your weekly limit"
CAP_TEXT = "You've hit your weekly limit · resets 11pm (UTC)"


@pytest.fixture
def laptop(ctx):
    return enrolled(Runner.objects.create(
        name="jj-laptop", workspace=ctx.ws, kind=Runner.EMDASH, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), owner=ctx.user, host="jj-laptop", capabilities=dict(CAPS)))


def _session(ctx, runner, key="task-1", **kw):
    s = Session.objects.create(workspace=ctx.ws, title=key, created_by=ctx.user, **kw)
    RunnerBinding.objects.create(session=s, runner=runner, session_key=key, host=runner.host,
                                 transcript_id="t-" + key, thread_key=str(s.id))
    return s


def _turn(session, status=Turn.QUEUED, **kw):
    kw.setdefault("enqueued_by", session.created_by)
    return Turn.objects.create(chat_session=session, workspace=session.workspace,
                               origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="run the weekly goal review",
                               idempotency_key=uuid.uuid4().hex, status=status, **kw)


def _cap(runner, capture, *, note=CAP_NOTE, until=True):
    with capture(execute=True):
        services.pause(runner, note=note, until=timezone.now() + dt.timedelta(hours=3) if until else None)
    runner.refresh_from_db()


def _held_why(session):
    session = Session.objects.select_related("runner_binding__runner").get(pk=session.pk)
    return cap_pause.held_why(session, session.runner_binding.runner)


# --- what the pause holds up moves -------------------------------------------------------

def test_a_cap_pause_moves_a_session_with_a_queued_message_and_says_why(
        ctx, laptop, django_capture_on_commit_callbacks):
    s = _session(ctx, laptop)
    msg = _turn(s)
    _cap(laptop, django_capture_on_commit_callbacks)

    assert _bound_to(s) == ctx.new.id
    h = SessionHandoff.objects.get(session=s)
    assert (h.source_runner_id, h.target_runner_id) == (laptop.id, ctx.new.id)
    assert not h.carry_on
    assert handoff.move_notice(h).startswith(
        "Moved to cloud-new because jj-laptop hit its Claude usage cap.")
    msg.refresh_from_db()
    assert msg.status == Turn.QUEUED and msg.pinned_runner_id is None  # it follows the binding
    assert _held_why(s) == ""


def test_a_run_the_cap_cut_short_is_carried_on_on_the_target(
        ctx, laptop, django_capture_on_commit_callbacks):
    s = _session(ctx, laptop)
    now = timezone.now()
    run = _turn(s, status=Turn.DONE, claimed_by=laptop, claimed_at=now - dt.timedelta(seconds=13),
                finished_at=now, result_note=CAP_TEXT,
                origin_ref={"schedule_id": 47, "schedule_name": "Weekly goal review"})
    transcript_ingest.record_transcript(s, [{"index": 1, "role": "tool_use", "text": "", "content": {
        "id": "a", "name": "Agent", "input": {"description": "Read the goals"}}}])
    _cap(laptop, django_capture_on_commit_callbacks)

    assert _bound_to(s) == ctx.new.id
    h = SessionHandoff.objects.get(session=s)
    assert h.carry_on and h.carries_on_from_id == run.pk
    assert "1 of its steps had no answer" in h.brief and "Read the goals" not in h.brief
    assert "ended at the cap" in h.brief and "run the weekly goal review" in h.brief
    # Settled, the turn on the target carries the work on as the run it was cut from.
    h = handoff.settle(h)
    assert h.turn is not None and h.turn.pinned_runner_id == ctx.new.id
    assert (h.turn.origin_ref or {}).get(services.CONTINUES) == str(run.pk)
    # Carried on once: the clock finds nothing more to do.
    cap_pause.tick()
    assert SessionHandoff.objects.filter(session=s).count() == 1


def _capped_scheduled_run(ctx, laptop):
    """A scheduled run the laptop finished DONE as its session opened, then the cap answered."""
    agent = Agent.objects.create(slug="goals-agent", name="Goals", workspace=ctx.ws, owner=ctx.user)
    s = _session(ctx, laptop, agent=agent)
    now = timezone.now()
    run = Turn.objects.create(
        agent=agent, canopy_session=s, workspace=s.workspace, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
        prompt="/eva:goals", idempotency_key=uuid.uuid4().hex, status=Turn.DONE,
        enqueued_by=ctx.user, claimed_by=laptop, claimed_at=now - dt.timedelta(seconds=13),
        finished_at=now, result_note=CAP_TEXT)
    return s, run


def test_a_run_already_carried_on_is_not_queued_again_by_the_laptops_report(
        ctx, laptop, django_capture_on_commit_callbacks):
    """The laptop pauses (which moves the session and carries the run on), then reports
    the same run capped. Only one of the two may do the work, or it is done twice."""
    s, run = _capped_scheduled_run(ctx, laptop)
    _cap(laptop, django_capture_on_commit_callbacks)
    assert SessionHandoff.objects.get(session=s).carries_on_from_id == run.pk

    assert services.requeue_capped_session(run, attempt="cap-1", note=CAP_TEXT) is False
    run.refresh_from_db()
    assert run.status == Turn.DONE


def test_a_run_the_laptops_report_queued_again_is_not_carried_on_too(
        ctx, laptop, django_capture_on_commit_callbacks):
    """The other order: the report lands first, so the move has nothing left to carry on."""
    s, run = _capped_scheduled_run(ctx, laptop)
    services.pause(laptop, note=CAP_NOTE, until=timezone.now() + dt.timedelta(hours=3))
    assert services.requeue_capped_session(run, attempt="cap-1", note=CAP_TEXT) is True

    cap_pause.sweep(laptop.pk)
    assert not SessionHandoff.objects.filter(session=s).exists()


def test_a_turn_ending_after_the_pause_moves_its_session(ctx, laptop, django_capture_on_commit_callbacks):
    from apps.harness.turn_close import close_turn

    s = _session(ctx, laptop)
    running = _turn(s, status=Turn.RUNNING, claimed_by=laptop, claimed_at=timezone.now())
    msg = _turn(s)
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id  # a turn still drives it: not moved mid-run

    with django_capture_on_commit_callbacks(execute=True):
        close_turn(running, Turn.DONE, from_states=[Turn.RUNNING])
    assert _bound_to(s) == ctx.new.id
    msg.refresh_from_db()
    assert msg.status == Turn.QUEUED


# --- what stays --------------------------------------------------------------------------

def test_an_idle_session_stays_on_the_capped_laptop(ctx, laptop, django_capture_on_commit_callbacks):
    s = _session(ctx, laptop)
    _turn(s, status=Turn.DONE, claimed_by=laptop, claimed_at=timezone.now() - dt.timedelta(days=1),
          result_note="all done")
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id
    assert not SessionHandoff.objects.filter(session=s).exists()
    assert _held_why(s) == ""  # nothing waits on it: nothing to explain


def test_a_sensitive_or_pinned_session_stays_and_says_why(ctx, laptop, django_capture_on_commit_callbacks):
    private = _session(ctx, laptop, key="private", metadata={rr.METADATA_KEY: [rr.SENSITIVE_DATA]})
    _turn(private)
    pinned = _session(ctx, laptop, key="pinned")
    _turn(pinned, pinned_runner=laptop)
    _cap(laptop, django_capture_on_commit_callbacks)

    assert _bound_to(private) == laptop.id and _bound_to(pinned) == laptop.id
    assert "sensitive conversation" in _held_why(private)
    assert "pinned to jj-laptop" in _held_why(pinned)
    # The row the feed reads carries it, and only while the cap pause holds.
    row = session_row.session_out(Session.objects.get(pk=pinned.pk), viewer=ctx.user)
    assert "pinned to jj-laptop" in row["held_why"]
    services.unpause(laptop)
    assert _held_why(pinned) == ""


def test_with_nowhere_to_go_it_stays_and_says_why(ctx, laptop, django_capture_on_commit_callbacks):
    Runner.objects.filter(pk=ctx.new.pk).update(status=Runner.RETIRED)
    Runner.objects.filter(pk=ctx.old.pk).update(status=Runner.RETIRED)
    s = _session(ctx, laptop)
    _turn(s)
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id
    assert "no other runner" in _held_why(s)


# --- what this never touches ---------------------------------------------------------------

def test_a_persons_own_pause_moves_nothing(ctx, laptop, django_capture_on_commit_callbacks):
    s = _session(ctx, laptop)
    _turn(s)
    _cap(laptop, django_capture_on_commit_callbacks, note="going offline for a bit", until=False)
    assert laptop.paused and laptop.unpause_at is None
    assert _bound_to(s) == laptop.id
    assert cap_pause.tick() == 0
    assert not SessionHandoff.objects.filter(session=s).exists()


def test_a_timed_pause_that_is_not_the_cap_moves_nothing(ctx, laptop, django_capture_on_commit_callbacks):
    s = _session(ctx, laptop)
    _turn(s)
    _cap(laptop, django_capture_on_commit_callbacks, note="maintenance window")
    assert laptop.unpause_at is not None and not cap_pause.is_cap_pause(laptop)
    assert _bound_to(s) == laptop.id


def test_a_cloud_box_cap_pause_is_left_to_its_own_rotation(ctx, django_capture_on_commit_callbacks):
    s = _session(ctx, ctx.old)
    _turn(s)
    _cap(ctx.old, django_capture_on_commit_callbacks)
    assert ctx.old.paused and not cap_pause.is_cap_pause(ctx.old)
    assert _bound_to(s) == ctx.old.id
    assert not SessionHandoff.objects.filter(session=s).exists()
    assert cap_pause.tick() == 0


def test_a_chat_turn_queued_again_for_the_cap_runs_elsewhere_now(
        ctx, laptop, django_capture_on_commit_callbacks):
    # The runner pauses first, then reports the turn capped (`runner_protocol.finish`):
    # the message goes back in the queue behind the session's binding, and the session moves.
    s = _session(ctx, laptop)
    turn = _turn(s, status=Turn.RUNNING, claimed_by=laptop, claimed_at=timezone.now())
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id  # still running when the pause landed

    with django_capture_on_commit_callbacks(execute=True):
        r = ctx.c.post(f"/api/harness/turns/{turn.pk}/finish", content_type="application/json", data={
            "status": "failed", "result_note": CAP_TEXT, "session_key": "task-1",
            "capped_attempt": "a1"})
    assert r.status_code == 200, r.content
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED
    assert _bound_to(s) == ctx.new.id
    assert not SessionHandoff.objects.get(session=s).carry_on  # the queued message itself runs


# --- a run the cap cut after it had worked for a while ----------------------------------

def _long_run(ctx, laptop, *, ended=dt.timedelta(minutes=1), note=CAP_TEXT):
    s = _session(ctx, laptop)
    now = timezone.now()
    run = _turn(s, status=Turn.DONE, claimed_by=laptop, claimed_at=now - dt.timedelta(hours=2), finished_at=now - ended,
                result_note=note, initiator_kind="user", initiator_user=ctx.user)
    return s, run


def test_a_run_that_had_worked_for_hours_is_carried_on_too(ctx, laptop, django_capture_on_commit_callbacks):
    s, run = _long_run(ctx, laptop)
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == ctx.new.id
    assert SessionHandoff.objects.get(session=s).carries_on_from_id == run.pk


def test_with_nowhere_to_go_a_cut_off_chat_carries_on_after_the_reset(
        ctx, laptop, django_capture_on_commit_callbacks):
    Runner.objects.filter(pk__in=[ctx.new.pk, ctx.old.pk]).update(status=Runner.RETIRED)
    s, run = _long_run(ctx, laptop)
    _cap(laptop, django_capture_on_commit_callbacks)
    cap_pause.tick()
    assert _bound_to(s) == laptop.id and "no other runner" in _held_why(s)
    again = Turn.objects.get(chat_session=s, status=Turn.QUEUED)        # one, however often the clock looks
    assert (again.origin_ref or {}).get(services.CONTINUES) == str(run.pk) and "usage limit" in again.prompt
    assert again.origin_ref["after_cap"]


def test_a_run_that_already_carried_on_once_does_not_start_again_at_every_reset(
        ctx, laptop, django_capture_on_commit_callbacks):
    Runner.objects.filter(pk__in=[ctx.new.pk, ctx.old.pk]).update(status=Runner.RETIRED)
    s, run = _long_run(ctx, laptop)
    Turn.objects.filter(pk=run.pk).update(origin_ref={**(run.origin_ref or {}), "fault_retry": "resumed"})
    _cap(laptop, django_capture_on_commit_callbacks)
    cap_pause.tick()
    assert not Turn.objects.filter(chat_session=s, status=Turn.QUEUED).exists()


@pytest.mark.parametrize("case", ["went_on_after_a_cap_before", "asker_left"])
def test_such_a_run_is_not_carried_on_elsewhere_either(ctx, laptop, django_capture_on_commit_callbacks, case):
    s, run = _long_run(ctx, laptop)
    if case == "asker_left":
        gone = User.objects.create_user("gone", "gone@dimagi.com", "pw", is_active=False)
        Turn.objects.filter(pk=run.pk).update(initiator_user=gone)
    else:
        Turn.objects.filter(pk=run.pk).update(origin_ref={**(run.origin_ref or {}), "after_cap": True})
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id and Turn.objects.filter(chat_session=s).count() == 1


@pytest.mark.parametrize("case", ["ended_long_before", "finished_its_work"])
def test_a_run_the_cap_did_not_cut_is_not_carried_on(ctx, laptop, django_capture_on_commit_callbacks, case):
    s, _run = (_long_run(ctx, laptop, ended=dt.timedelta(hours=1)) if case == "ended_long_before" else
               _long_run(ctx, laptop, note="All pages built."))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id and Turn.objects.filter(chat_session=s).count() == 1


# --- only the run the limit cut, once, and not past a person's word ----------------------

def _said(s, *lines):
    """(role, text, how long ago) or with the turn it delivered."""
    for i, (role, text, ago, *turn) in enumerate(lines):
        m = Message.objects.create(session=s, turn_index=i, role=role, plaintext=text, typed=role == "user",
                                   content={"api_error": True} if text == CAP_TEXT else {},
                                   source_turn_id=turn[0].pk if turn else None)
        Message.objects.filter(pk=m.pk).update(created_at=timezone.now() - ago)


@pytest.mark.parametrize("chat", [True, False])
@pytest.mark.parametrize("finished", [dt.timedelta(days=3), dt.timedelta(minutes=5)])
def test_an_answered_request_is_not_started_again_when_the_terminal_hits_the_limit(
        ctx, laptop, django_capture_on_commit_callbacks, chat, finished):
    mate = User.objects.create_user("mate", "mate@dimagi.com", "pw")
    s, run = _long_run(ctx, laptop, ended=finished, note="The report is ready.")
    Turn.objects.filter(pk=run.pk).update(
        initiator_user=mate, claimed_at=timezone.now() - finished - dt.timedelta(minutes=1),
        **({} if chat else {"chat_session": None, "canopy_session": s, "agent": Agent.objects.create(
            slug="goals", name="Goals", workspace=ctx.ws, owner=ctx.user)}))
    m = dt.timedelta(minutes=1)
    _said(s, ("user", "run the weekly goal review", finished + m, run), ("assistant", "The report is ready.", finished),
          ("user", "now my own thing", 2 * m), ("assistant", CAP_TEXT, m))
    RunnerBinding.objects.filter(session=s).update(last_interacted_at=timezone.now() - dt.timedelta(minutes=3))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id
    assert not SessionHandoff.objects.filter(session=s).exists() and Turn.objects.count() == 1


def test_a_run_whose_turn_ended_as_it_started_is_still_carried_on(ctx, laptop, django_capture_on_commit_callbacks):
    s, run = _capped_scheduled_run(ctx, laptop)
    ago = timezone.now() - dt.timedelta(hours=2)
    Turn.objects.filter(pk=run.pk).update(claimed_at=ago, finished_at=ago, result_note="")
    _said(s, ("user", "/eva:goals", dt.timedelta(hours=2), run), ("assistant", CAP_TEXT, dt.timedelta(minutes=1)))
    RunnerBinding.objects.filter(session=s).update(last_interacted_at=timezone.now() - dt.timedelta(minutes=3))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert SessionHandoff.objects.get(session=s).carries_on_from_id == run.pk


def _moved_on(ctx, laptop, capture):
    s, run = _long_run(ctx, laptop)
    _cap(laptop, capture)
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    return s, run, h


def test_two_capped_laptops_do_not_pass_one_run_back_and_forth(ctx, laptop, django_capture_on_commit_callbacks):
    """The first box is free again by the time the second hits its own limit."""
    s, run, h = _moved_on(ctx, laptop, django_capture_on_commit_callbacks)
    services.unpause(laptop)
    second = Runner.objects.get(pk=ctx.new.pk)
    Runner.objects.filter(pk=second.pk).update(kind=Runner.EMDASH)
    second.refresh_from_db()
    now = timezone.now()
    Turn.objects.filter(pk=h.turn_id).update(status=Turn.DONE, claimed_by=second, claimed_at=now, finished_at=now,
                                             result_note=CAP_TEXT)
    _cap(second, django_capture_on_commit_callbacks)
    assert _bound_to(s) == second.id and SessionHandoff.objects.filter(session=s).count() == 1


def _writes(ctx, s, text="never mind"):
    return services.enqueue_turn(session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt=text, enqueued_by=ctx.user,
                                 idempotency_key=uuid.uuid4().hex,
                                 initiator=who.for_user(ctx.user, via="chat", assurance="session"))[0]


def _waiting_here(ctx, laptop, capture):
    Runner.objects.filter(pk__in=[ctx.new.pk, ctx.old.pk]).update(status=Runner.RETIRED)
    s, run = _long_run(ctx, laptop)
    _cap(laptop, capture)
    return s, Turn.objects.get(chat_session=s, status=Turn.QUEUED)


def test_never_mind_withdraws_the_queued_carry_on(ctx, laptop, django_capture_on_commit_callbacks):
    s, again = _waiting_here(ctx, laptop, django_capture_on_commit_callbacks)
    said = _writes(ctx, s)
    again.refresh_from_db()
    assert again.status == Turn.CANCELLED and "a person has written since" in again.result_note
    cap_pause.tick()
    assert list(Turn.objects.filter(chat_session=s, status=Turn.QUEUED)) == [said]


@pytest.mark.parametrize("ago,withdrawn", [(dt.timedelta(0), True), (dt.timedelta(days=2), False), (None, False)])
def test_so_does_a_line_typed_in_the_terminal_but_not_an_old_one_uploaded_late(
        ctx, laptop, django_capture_on_commit_callbacks, ago, withdrawn):
    s, again = _waiting_here(ctx, laptop, django_capture_on_commit_callbacks)
    record = {} if ago is None else {"at": (timezone.now() - ago).isoformat()}
    transcript_ingest.record_transcript(s, [
        {"index": 40, "role": "user", "text": "never mind", "content": {"record": record}}])
    again.refresh_from_db()
    assert (again.status == Turn.CANCELLED) is withdrawn


def test_canopys_own_turns_withdraw_nothing(ctx, laptop, django_capture_on_commit_callbacks):
    s, again = _waiting_here(ctx, laptop, django_capture_on_commit_callbacks)
    services.enqueue_turn(session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="x", enqueued_by=ctx.user,
                          idempotency_key="t", origin_ref={"transfer_from": "old"},
                          initiator=who.for_user(ctx.user, via="transfer", assurance=""))
    again.refresh_from_db()
    assert again.status == Turn.QUEUED


def test_never_mind_after_the_move_still_brings_the_work_over_but_does_not_carry_on(
        ctx, laptop, django_capture_on_commit_callbacks):
    s, _run, h = _moved_on(ctx, laptop, django_capture_on_commit_callbacks)
    assert h.turn.origin_ref["after_cap"] and "do the work now" not in h.turn.prompt
    _writes(ctx, s)
    h.refresh_from_db()
    h.turn.refresh_from_db()
    assert h.turn.status == Turn.QUEUED and not h.carry_on
    assert "Do not carry on" in h.turn.prompt and "do it now, here" not in h.turn.prompt


@pytest.mark.parametrize("where", ["chat", "terminal"])
def test_never_mind_before_the_moved_work_is_handed_over(ctx, laptop, django_capture_on_commit_callbacks, where):
    s, _run = _long_run(ctx, laptop)
    transcript_ingest.record_transcript(s, [{"index": 30, "role": "tool_use", "text": "", "content": {
        "id": "a", "name": "Agent", "input": {"description": "Read the goals"}}}])
    _cap(laptop, django_capture_on_commit_callbacks)
    if where == "chat":
        _writes(ctx, s)
    else:
        transcript_ingest.record_transcript(s, [{"index": 40, "role": "user", "text": "never mind",
                                                 "content": {"record": {"at": timezone.now().isoformat()}}}])
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    assert "Do not carry on" in h.turn.prompt and not h.carry_on
    assert "1 of its steps had no answer" in h.turn.prompt and "Read the goals" not in h.turn.prompt
    assert "Start none of it again unless they ask" in h.turn.prompt and "You may start" not in h.turn.prompt


def test_a_message_stopped_after_the_limit_starts_nothing(ctx, laptop, django_capture_on_commit_callbacks):
    """The person wrote, then pressed Stop: the run before is not picked up behind them."""
    s, _run = _long_run(ctx, laptop)
    services.cancel_turn(_writes(ctx, s), by="jj")
    _cap(laptop, django_capture_on_commit_callbacks)
    assert not Turn.objects.filter(chat_session=s, status=Turn.QUEUED).exists()
    assert not SessionHandoff.objects.filter(session=s).exists()


@pytest.mark.parametrize("moved", [False, True])
def test_a_message_that_is_itself_refused_withdraws_nothing(ctx, laptop, django_capture_on_commit_callbacks, moved):
    agent = Agent.objects.create(slug="g", name="G", workspace=ctx.ws, owner=ctx.user)
    if not moved:
        Runner.objects.filter(pk__in=[ctx.new.pk, ctx.old.pk]).update(status=Runner.RETIRED)
    s, _run = _long_run(ctx, laptop)
    Session.objects.filter(pk=s.pk).update(agent=agent)
    _cap(laptop, django_capture_on_commit_callbacks)
    if moved:
        handoff.settle(SessionHandoff.objects.get(session=s))
    waits = Turn.objects.get(chat_session=s, status=Turn.QUEUED)
    s.refresh_from_db()
    contact = Contact.objects.create(workspace=ctx.ws, email="x@out.org")
    refused, _ = services.enqueue_turn(session=s, origin="slack", prompt="hi", idempotency_key="k",
                                       initiator=who.Initiator("contact", "slack", "", contact=contact))
    prompt = waits.prompt
    waits.refresh_from_db()
    assert refused.status == Turn.CANCELLED and waits.status == Turn.QUEUED and waits.prompt == prompt


def test_never_mind_by_mail_reaches_the_work_in_the_other_session(ctx, laptop, django_capture_on_commit_callbacks):
    agent = Agent.objects.create(slug="g", name="G", workspace=ctx.ws, owner=ctx.user)
    s, run = _long_run(ctx, laptop)
    Session.objects.filter(pk=s.pk).update(agent=agent)
    anchor = Session.objects.create(workspace=ctx.ws, agent=agent, title="mail")
    Turn.objects.filter(pk=run.pk).update(chat_session=anchor, canopy_session=s, origin="email")
    _cap(laptop, django_capture_on_commit_callbacks)
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    assert h.carry_on
    services.enqueue_turn(session=anchor, origin="email", prompt="never mind", idempotency_key="m2",
                          enqueued_by=ctx.user, initiator=who.for_user(ctx.user, via="email", assurance=""))
    h.refresh_from_db()
    assert not h.carry_on


@pytest.mark.parametrize("how", ["stop", "archive"])
def test_stopped_or_archived_on_its_way_it_arrives_and_does_not_carry_on(
        ctx, laptop, django_capture_on_commit_callbacks, how):
    s, _run = _long_run(ctx, laptop)
    _cap(laptop, django_capture_on_commit_callbacks)
    s = Session.objects.get(pk=s.pk)
    if how == "stop":
        assert control.stop_session(s, by="Jo", user=ctx.user)
    else:
        control.archive_session(s)
    h = handoff.settle(SessionHandoff.objects.get(session=s))
    assert not h.carry_on and services.CONTINUES not in (h.turn.origin_ref or {})
    assert "Do not carry on" in h.turn.prompt


def test_nothing_goes_on_elsewhere_for_somebody_who_may_no_longer_write_there(
        ctx, laptop, django_capture_on_commit_callbacks):
    s, run = _long_run(ctx, laptop)
    Turn.objects.filter(pk=run.pk).update(initiator_user=User.objects.create_user("left", "left@dimagi.com", "pw"))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == laptop.id and not SessionHandoff.objects.filter(session=s).exists()


def _mail_run(ctx, laptop):
    agent = Agent.objects.create(slug="g", name="G", workspace=ctx.ws, owner=ctx.user)
    s, run = _long_run(ctx, laptop)
    Session.objects.filter(pk=s.pk).update(agent=agent)
    anchor = Session.objects.create(workspace=ctx.ws, agent=agent, title="mail")
    Turn.objects.filter(pk=run.pk).update(chat_session=anchor, canopy_session=s, origin="email")
    return s, anchor


def test_a_second_mail_sent_before_the_limit_does_not_strand_the_first(ctx, laptop, django_capture_on_commit_callbacks):
    s, anchor = _mail_run(ctx, laptop)
    services.enqueue_turn(session=anchor, origin="email", prompt="attach the budget too", idempotency_key="m2",
                          enqueued_by=ctx.user, initiator=who.for_user(ctx.user, via="email", assurance=""))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert _bound_to(s) == ctx.new.id and SessionHandoff.objects.get(session=s).carry_on


def test_an_outsiders_mail_on_the_thread_does_not_end_a_members_work(ctx, laptop, django_capture_on_commit_callbacks):
    s, anchor = _mail_run(ctx, laptop)
    _cap(laptop, django_capture_on_commit_callbacks)
    contact = Contact.objects.create(workspace=ctx.ws, email="x@out.org")
    Turn.objects.create(chat_session=anchor, origin="email", prompt="thanks!", status=Turn.QUEUED, idempotency_key="c",
                        initiator_kind="contact", initiator_contact=contact, capability="ask")
    assert handoff.settle(SessionHandoff.objects.get(session=s)).carry_on


def test_a_message_canopy_sent_goes_on_whoever_answers_for_it(ctx, laptop, django_capture_on_commit_callbacks):
    s, run = _long_run(ctx, laptop)
    Turn.objects.filter(pk=run.pk).update(initiator_kind="system", initiator_via="child_done",
                                          initiator_user=User.objects.create_user("mate", "mate@dimagi.com", "pw"))
    _cap(laptop, django_capture_on_commit_callbacks)
    assert SessionHandoff.objects.get(session=s).carry_on


def test_a_message_an_admission_rule_rejected_withdraws_nothing(ctx, laptop, django_capture_on_commit_callbacks):
    s, again = _waiting_here(ctx, laptop, django_capture_on_commit_callbacks)
    _turn(s, status=Turn.CANCELLED, initiator_kind="user", initiator_user=ctx.user, result_note="rejected: budget")
    assert not person_wrote.wrote_since(s, again.created_at)


def test_who_lost_the_chat_while_it_was_on_its_way_has_nothing_started(
        ctx, laptop, django_capture_on_commit_callbacks):
    mate = User.objects.create_user("mate", "mate@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=mate, workspace=ctx.ws, role="editor")
    s, run = _long_run(ctx, laptop)
    Turn.objects.filter(pk=run.pk).update(initiator_user=mate)
    theirs = SessionParticipant.objects.create(session=s, user=mate, role="editor")
    _cap(laptop, django_capture_on_commit_callbacks)
    theirs.delete()
    h = SessionHandoff.objects.get(session=s)
    assert h.carry_on and not handoff.settle(h).carry_on
