"""Faults are the fleet's, not the person's (apps/canopy_sessions/faults.py, feed.py).

A session that stalled, was never picked up, or whose unattended run failed is `working`
with a `delayed` marker: never on the person's feed, never a push, and handed to a failure
investigation whose holder the marker names. A person's own work that was cut off is resumed
once; when nothing is coming it is `yours`, and says so. Their own unsent text in the prompt
box is `yours` and blocking. A paused/offline box is told to its OWNER once,
per runner (`feed_status` "parked"), and to nobody else.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import carry_on, faults, feed, provenance, staleness, transcript_read
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.harness.ledger import append_events
from apps.harness.models import FailureInvestigation, Runner, Turn
from apps.harness.services import CONTINUES
from apps.harness.testing import enrolled
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(settings):
    settings.CANOPY_AUTO_DEBUG = True
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    mate = User.objects.create_user("mate", "mate@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    for u, role in ((jj, WorkspaceMembership.OWNER), (mate, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=role)
    for slug in ("hal", "ada"):
        login = User.objects.create_user(slug, f"{slug}@dimagi-ai.com", "pw")
        WorkspaceMembership.objects.create(user=login, workspace=ws, role=WorkspaceMembership.EDITOR)
        agent = Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=jj, user=login)
    looks_into_failures(agent)
    laptop = enrolled(Runner.objects.create(
        name="jj-laptop", workspace=ws, kind=Runner.LOCAL, status=Runner.ONLINE, host="mac",
        last_heartbeat_at=timezone.now(), owner=jj))
    c = Client()
    c.force_login(jj)
    return SimpleNamespace(jj=jj, mate=mate, ws=ws, hal=Agent.objects.get(slug="hal"), laptop=laptop, c=c)


def _chat(w, *, runner=None, created_by=None, said=(("user", "Ship it"),)):
    s = Session.objects.create(workspace=w.ws, agent=w.hal, title="chat", created_by=created_by or w.jj)
    for u in {w.jj, w.mate}:
        SessionParticipant.objects.create(session=s, user=u, role=SessionParticipant.EDITOR)
    if runner is not None:
        RunnerBinding.objects.create(session=s, runner=runner, session_key="task-1", live_seen_at=timezone.now())
    for i, (role, text) in enumerate(said):
        Message.objects.create(session=s, turn_index=i, role=role, plaintext=text, typed=role == "user")
    return s


def _turn(w, s, status, *, ago=dt.timedelta(minutes=2), claimed=True, **kw):
    now = timezone.now()
    return Turn.objects.create(
        chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="Ship it", status=status,
        idempotency_key=f"t-{Turn.objects.count()}", initiator_kind="user", initiator_user=w.jj,
        claimed_by=w.laptop if claimed else None, claimed_at=now - ago if claimed else None,
        finished_at=now - ago if status not in Turn.NON_TERMINAL else None, **kw)


def _row(w, s, *, as_=None):
    c = w.c
    if as_ is not None:
        c = Client()
        c.force_login(as_)
    rows = c.get("/api/canopy-sessions/", {"reply": "true", "state": "active"}).json()
    return next(r for r in rows if r["id"] == str(s.id))


# --- the person's own: held prompt --------------------------------------------------

def test_a_held_prompt_is_yours_and_blocking(world):
    s = _chat(world, runner=world.laptop)
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "collision"}}])
    row = _row(world, s)
    assert row["attention"]["move"] == "yours" and row["attention"]["blocking"] is True
    assert "send or clear the text" in row["attention"]["why"]
    assert row["attention"]["delayed"] is None
    assert row["feed_status"] == feed.WAITING


# --- the fleet's: each fault -------------------------------------------------------

def test_a_failed_unattended_run_is_delayed_off_the_feed_and_names_who_has_it(world):
    """Nobody is waiting on a schedule's run: its failure is the fleet's, not a person's move."""
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "On it.")))
    t = _turn(world, s, Turn.FAILED)
    Turn.objects.filter(pk=t.pk).update(initiator_kind="system", initiator_via="schedule")
    row = _row(world, s)
    assert row["attention"]["move"] == "working" and row["attention"]["running"] is False
    assert row["attention"]["delayed"]["kind"] == "failed"
    assert row["feed_status"] == ""
    assert push_services._worth_a_push(s, world.jj) is False
    # The investigation that holds it names who has it.
    inv = FailureInvestigation.objects.create(
        workspace=world.ws, fingerprint="fp-1", first_seen=timezone.now(), last_seen=timezone.now(),
        turn_ids=[str(t.pk)])
    delayed = _row(world, s)["attention"]["delayed"]
    assert (delayed["handled_by"], delayed["investigation_id"]) == ("Ada", inv.pk)
    # Handed to a person, it names them.
    FailureInvestigation.objects.filter(pk=inv.pk).update(status=FailureInvestigation.ESCALATED, handler=world.mate)
    assert _row(world, s)["attention"]["delayed"]["handled_by"] == "mate"


# --- a person's work that stopped partway ---------------------------------------------

CUT_OFF_NOTE = ("Deploying now.\n\nturn ended: cancelled (the adapter's own: canopy sent no cancel; "
                "adapter version unknown)")


def _is_theirs(w, s):
    a = _row(w, s)["attention"]
    return (a["move"], a["why"], a["running"], a["delayed"]) == ("yours", feed.STOPPED_PARTWAY, False, None)


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST])
def test_a_persons_turn_that_stopped_with_nothing_coming_is_their_move(world, status):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "On it.")))
    _turn(world, s, status, result_note="exit 1")
    assert _is_theirs(world, s)
    assert _row(world, s)["feed_status"] == feed.WAITING
    # The stuck-message alert (or its investigation's) tells them; a finish push would be a second notice.
    assert push_services._worth_a_push(s, world.jj) is False
    assert faults.sweep() == {"retried": 0, "opened": 0}


def test_a_cut_off_chat_is_resumed_once_then_is_its_persons(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Deploying now.")))
    t = _turn(world, s, Turn.FAILED, result_note=CUT_OFF_NOTE)
    before = _row(world, s)["attention"]
    assert (before["move"], before["why"], before["running"]) == ("working", feed.RESUMING_WHY, False)
    assert faults.sweep() == {"retried": 1, "opened": 0}

    t.refresh_from_db()
    assert t.status == Turn.FAILED   # what happened to it stays on record
    again = Turn.objects.exclude(pk=t.pk).get()
    assert again.status == Turn.QUEUED and again.chat_session_id == s.pk
    assert again.origin_ref[CONTINUES] == str(t.pk) and faults.retried_how(again) == "resumed"
    assert (again.initiator_kind, again.initiator_user) == ("user", world.jj)   # works for whoever it worked for
    assert "find out what was already done" in again.prompt and again.prompt.endswith("Ship it")
    assert faults.sweep() == {"retried": 0, "opened": 0}

    # Cut off again: no second try.
    Turn.objects.filter(pk=again.pk).update(status=Turn.FAILED, finished_at=timezone.now(), claimed_by=world.laptop,
                                            claimed_at=timezone.now(), result_note=CUT_OFF_NOTE)
    assert _is_theirs(world, s)
    assert faults.sweep() == {"retried": 0, "opened": 0}
    assert Turn.objects.count() == 2


def test_a_message_typed_into_the_run_that_was_cut_off_is_resumed_with_it(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Deploying now.")))
    host = _turn(world, s, Turn.FAILED, result_note=CUT_OFF_NOTE)
    rider = _turn(world, s, Turn.FAILED, rides_turn=host, result_note="delivered into the running turn — failed")
    # Even one canopy sent itself: whose work it is, is the run's.
    Turn.objects.filter(pk=rider.pk).update(initiator_kind="system", initiator_via="child_idle")
    assert _row(world, s)["attention"]["why"] == feed.RESUMING_WHY
    assert faults.sweep()["retried"] == 1
    assert Turn.objects.get(status=Turn.QUEUED).origin_ref[CONTINUES] == str(host.pk)


def test_canopys_own_message_in_a_persons_chat_is_theirs_and_resumed(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Dispatched.")))
    _turn(world, s, Turn.DONE, ago=dt.timedelta(minutes=9))
    t = _turn(world, s, Turn.FAILED, result_note="exit 1")
    Turn.objects.filter(pk=t.pk).update(initiator_kind="system", initiator_via="child_idle")
    assert _is_theirs(world, s)
    Turn.objects.filter(pk=t.pk).update(result_note=CUT_OFF_NOTE)
    assert _row(world, s)["attention"]["why"] == feed.RESUMING_WHY


@pytest.mark.parametrize("case", ["stopped", "lost", "old", "managed", "mail", "no_access"])
def test_a_cut_off_run_is_not_resumed_when_it_should_not_be(world, case):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Deploying now.")))
    t = _turn(world, s, Turn.LOST if case == "lost" else Turn.FAILED, result_note=CUT_OFF_NOTE,
              ago=dt.timedelta(hours=1) if case == "old" else dt.timedelta(minutes=2))
    if case == "stopped":
        append_events(t, [{"kind": "cancel_requested", "payload": {"by": "jj"}}])
    elif case == "managed":
        Session.objects.filter(pk=s.pk).update(ownership="managed")
    elif case == "mail":
        Turn.objects.filter(pk=t.pk).update(origin=Turn.ORIGIN_EMAIL)
    elif case == "no_access":
        out = User.objects.create_user("gone", "gone@example.com", "pw")
        Turn.objects.filter(pk=t.pk).update(initiator_user=out)
    assert _is_theirs(world, s)
    assert faults.sweep()["retried"] == 0
    assert Turn.objects.count() == 1


def test_a_resume_that_is_refused_is_the_persons_at_once(world, monkeypatch):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Deploying now.")))
    t = _turn(world, s, Turn.FAILED, result_note=CUT_OFF_NOTE)

    def refuse(*a, **k):
        raise ValueError("no")

    monkeypatch.setattr(carry_on, "after_cut_off", refuse)
    assert faults.sweep() == {"retried": 0, "opened": 0}
    assert _is_theirs(world, s)
    t.refresh_from_db()
    assert faults.retried_how(t) == ""   # nothing was tried, so no notice claims it was


def test_a_message_never_picked_up_is_investigated_once_and_names_who_has_it(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    _turn(world, s, Turn.DONE)
    before = _row(world, s)["attention"]
    assert before["move"] == "working" and before["delayed"]["kind"] == "unpicked"
    assert before["delayed"]["handled_by"] == "canopy"
    assert faults.sweep() == {"retried": 0, "opened": 1}
    inv = FailureInvestigation.objects.get(fingerprint__isnull=False, normalized_note__startswith="session-unpicked")
    delayed = _row(world, s)["attention"]["delayed"]
    assert (delayed["handled_by"], delayed["investigation_id"]) == ("Ada", inv.pk)
    assert _row(world, s)["feed_status"] == ""
    assert push_services._worth_a_push(s, world.jj) is False
    # Deduplicated per session: the next pass opens nothing and adds no occurrence.
    assert faults.sweep()["opened"] == 0
    inv.refresh_from_db()
    assert inv.occurrences == 1
    # The fault is counted in how the session went (Brain provenance).
    assert provenance.of(s)["faults"] == 1


def test_a_reply_still_landing_is_not_an_unpicked_message(world):
    """A turn's rows can trail its finish: nothing is investigated until they had time to land."""
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    t = _turn(world, s, Turn.DONE, ago=dt.timedelta(seconds=1))
    attention = _row(world, s)["attention"]
    assert (attention["why"], attention["delayed"]) == (feed.LANDING_WHY, None)
    assert faults.sweep() == {"retried": 0, "opened": 0}
    # Nothing landed in time: now it is a fault.
    Turn.objects.filter(pk=t.pk).update(finished_at=timezone.now() - staleness.DONE_LANDING_GRACE)
    assert faults.sweep() == {"retried": 0, "opened": 1}


def test_a_turn_that_finishes_while_the_sweep_reads_is_not_an_unpicked_message(world, monkeypatch):
    """The words are read with the turn open; by the time `turn_open` is asked it is done."""
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    t = _turn(world, s, Turn.RUNNING)
    prime = transcript_read.prime_page

    def then_it_finishes(rows, **kw):
        out = prime(rows, **kw)
        Message.objects.create(session=s, turn_index=1, role="assistant", plaintext="Shipped.")
        Turn.objects.filter(pk=t.pk).update(status=Turn.DONE, finished_at=timezone.now())
        return out

    monkeypatch.setattr(transcript_read, "prime_page", then_it_finishes)
    assert faults.sweep() == {"retried": 0, "opened": 0}


def test_a_message_withdrawn_by_stop_is_the_persons_not_a_fault(world):
    """Stop cancels the queued message behind the running one: the person withdrew it, so
    the session is theirs and the sweep opens nothing."""
    from apps.harness import services as harness_services

    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "On it."), ("user", "Done")))
    running = _turn(world, s, Turn.RUNNING)
    queued = _turn(world, s, Turn.QUEUED, claimed=False, ago=dt.timedelta(seconds=10))
    harness_services.cancel_turn(running, by="jj")
    harness_services.cancel_turn(queued, by="jj")
    Turn.objects.filter(pk=running.pk).update(status=Turn.CANCELLED, finished_at=timezone.now())
    queued.refresh_from_db()
    assert queued.status == Turn.CANCELLED
    attention = _row(world, s)["attention"]
    assert (attention["move"], attention["why"], attention["delayed"]) == ("yours", "stopped", None)
    assert faults.sweep() == {"retried": 0, "opened": 0}
    assert not FailureInvestigation.objects.filter(normalized_note__startswith="session-unpicked").exists()


def test_a_cancel_nobody_asked_for_still_reads_as_unpicked(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    _turn(world, s, Turn.CANCELLED, claimed=False)
    assert _row(world, s)["attention"]["delayed"]["kind"] == "unpicked"


def test_a_stall_is_investigated(world, monkeypatch):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working on it.")))
    _turn(world, s, Turn.DONE, ago=dt.timedelta(hours=1))
    stalled = feed.Facts(engine_running=True, last_activity_at=timezone.now() - dt.timedelta(minutes=45))
    monkeypatch.setattr(feed, "facts_for_page", lambda rows, viewer=None: [stalled for _ in rows])
    assert faults.sweep()["opened"] == 1
    assert FailureInvestigation.objects.filter(normalized_note__startswith="session-stalled").count() == 1


def test_an_agent_does_not_close_a_stall_while_its_message_is_unanswered(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    _turn(world, s, Turn.CANCELLED, claimed=False)
    assert faults.sweep()["opened"] == 1
    inv = FailureInvestigation.objects.get()
    c = Client()
    c.force_login(User.objects.get(username="ada"))

    def resolve(left):
        return c.post(f"/api/harness/failure-investigations/{inv.pk}/resolve",
                      {"note": "The cause is fixed.", "still_broken": left}, content_type="application/json")
    Session.objects.filter(pk=s.pk).update(status=Session.ARCHIVED)   # closing it answered nobody
    r = resolve("")
    assert r.status_code == 409 and str(s.pk) in r.json()["detail"]
    Message.objects.create(session=s, turn_index=9, role="assistant", plaintext="Shipped.")
    assert faults.unanswered(inv) is None and resolve("").status_code == 200


def test_a_dropped_unclaimed_message_is_offered_again_once(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    t = _turn(world, s, Turn.MISSED, claimed=False)
    assert faults.sweep()["retried"] == 1
    t.refresh_from_db()
    assert t.status == Turn.QUEUED and t.origin_ref[faults.RETRIED] == "reoffered"
    assert _row(world, s)["attention"]["why"] == "queued"
    # Once only: dropped again, it is investigated, not offered a third time.
    Turn.objects.filter(pk=t.pk).update(status=Turn.MISSED, finished_at=timezone.now())
    assert faults.sweep() == {"retried": 0, "opened": 1}


def test_a_failed_delivery_that_never_landed_is_retried_once(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Done before.")))
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "delivery_failed", "landed": "no"}}])
    assert faults.sweep()["retried"] == 1
    t.refresh_from_db()
    assert t.status == Turn.QUEUED and t.claimed_by_id is None and t.origin_ref[faults.RETRIED] == "retried"


def test_a_failed_turn_that_did_run_is_not_retried(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Half done.")))
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "delivery_confirmed", "landed": "yes"}}])
    faults.sweep()
    t.refresh_from_db()
    assert t.status == Turn.FAILED


# --- the box: one notice for its owner ---------------------------------------------

def test_the_owner_of_a_paused_box_gets_the_notice_and_nobody_else_does(world):
    Runner.objects.filter(pk=world.laptop.pk).update(status=Runner.PAUSED)
    s = _chat(world, runner=world.laptop, created_by=world.mate)
    _turn(world, s, Turn.QUEUED, claimed=False)
    mine = _row(world, s)
    assert mine["attention"]["move"] == "working"
    assert mine["attention"]["why"] == "waiting for jj-laptop"
    assert mine["feed_status"] == feed.PARKED
    # The colleague whose session it is: not their box, so no notice (and not their move).
    theirs = _row(world, s, as_=world.mate)
    assert theirs["attention"]["move"] == "working" and theirs["feed_status"] == ""
    assert push_services._worth_a_push(s, world.mate) is False


def test_someone_elses_box_tells_me_nothing(world):
    box = enrolled(Runner.objects.create(
        name="mate-laptop", workspace=world.ws, kind=Runner.LOCAL, status=Runner.PAUSED, host="mac",
        last_heartbeat_at=timezone.now(), owner=world.mate))
    s = _chat(world, runner=box)
    _turn(world, s, Turn.QUEUED, claimed=False)
    row = _row(world, s)
    assert row["attention"]["why"] == "waiting for mate-laptop"
    assert row["feed_status"] == ""



# --- a usage limit reached part way ---------------------------------------------------

CAPPED_NOTE = ("Built the first two pages.\n\nYou've hit your weekly limit\n\n[runner] out of Claude usage — every Claude "
               "credential on this box is exhausted (tried: a, b). You've hit your weekly limit This runner has paused "
               "itself until 2026-12-21T23:00Z so other runners take its work")


def test_a_chat_the_usage_limit_cut_part_way_carries_on_by_itself(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Built the first two pages.")))
    t = _turn(world, s, Turn.FAILED, result_note=CAPPED_NOTE)
    Runner.objects.filter(pk=world.laptop.pk).update(paused=True, paused_at=timezone.now())
    assert _row(world, s)["attention"]["why"] == feed.RESUMING_WHY
    assert faults.sweep() == {"retried": 1, "opened": 0}
    again = Turn.objects.exclude(pk=t.pk).get()
    assert again.status == Turn.QUEUED and again.origin_ref[CONTINUES] == str(t.pk)    # it waits for the runner
    assert "usage limit" in again.prompt and "find out what was already done" in again.prompt
    assert "by a fault" not in again.prompt
    assert faults.sweep()["retried"] == 0


def test_being_out_of_credit_is_not_carried_on(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working.")))
    _turn(world, s, Turn.FAILED, result_note="Working.\n\n[runner] out of credit — every Claude credential on this box is "
                                             "out of credit. This will NOT clear on its own")
    assert faults.sweep()["retried"] == 0 and _is_theirs(world, s)


@pytest.mark.parametrize("case", ["left_canopy", "private", "carried_on_before"])
def test_a_capped_chat_that_must_not_go_on_by_itself(world, case, monkeypatch):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working.")))
    t = _turn(world, s, Turn.FAILED, result_note=CAPPED_NOTE)
    assert faults.may_carry_on_here(s, t)
    if case == "left_canopy":
        t.initiator_user.is_active = False
    elif case == "private":
        monkeypatch.setattr(faults.sensitivity, "is_sensitive", lambda session: True)
    else:
        t.origin_ref = {**(t.origin_ref or {}), faults.RETRIED: "resumed"}
    assert not faults.may_carry_on_here(s, t)


def test_a_run_started_in_a_lower_role_goes_on_in_it(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working.")))
    t = _turn(world, s, Turn.FAILED, result_note=CAPPED_NOTE)
    Turn.objects.filter(pk=t.pk).update(origin_ref={**(t.origin_ref or {}), "acts_as": "viewer"})
    assert faults.sweep()["retried"] == 1
    assert Turn.objects.exclude(pk=t.pk).get().origin_ref["acts_as"] == "viewer"


@pytest.mark.parametrize("known", [True, False])
def test_a_line_typed_in_the_terminal_since_the_limit_leaves_it_to_the_person(world, known):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working.")))
    _turn(world, s, Turn.FAILED, result_note=CAPPED_NOTE)
    Message.objects.create(session=s, role=Message.USER, plaintext="never mind", typed=True, turn_index=50,
                           content={"record": {"at": timezone.now().isoformat()} if known else {}})
    assert faults.sweep()["retried"] == (0 if known else 1)
