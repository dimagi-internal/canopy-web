"""A session set to close when finished is judged by its work and its agent's `finished`, never by its closing words."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain import fix_done, fixes
from apps.brain.models import BrainOutput
from apps.canopy_sessions import close_policy, housekeeping, ownership, staleness
from apps.canopy_sessions.models import Message, Session
from apps.harness import drills, services, session_sync
from apps.harness.models import RunnerDrill, Turn
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.accounts import logged_in
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world, member, user

from .fixtures.session_ownership import A, U, _session, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w

#: The report a fix session really ended on, its finding already done: read as a question, it was handed to its person.
REPORT = ("Finding 247 is fixed and marked done.\n\n**One exception I kept:** infrastructure changes still need your "
          "yes. If you want agents to decide those too, tell me and I'll remove it.\n\nSession complete")
PR = "https://github.com/acme/widgets/pull/7"


def _settle(session):
    [row] = housekeeping.settle(dry_run=False, session_ids=[session.pk])
    session.refresh_from_db()
    return row


def _say(session, kind):
    Session.objects.filter(pk=session.pk).update(handback=kind, handback_at=timezone.now())
    Turn.objects.filter(pk=staleness.driving_turns_of(session).order_by("-created_at").first().pk).update(handback=kind)


# -- a session with no work named ----------------------------------------------------

def _plain(w, words=REPORT, *, enabled=True, said="finished", **turn):
    """An auto session set to close (or not) before its one turn ran; `said` is its agent's handback."""
    session, t = _session(w, ((U, "go"), (A, words)), origin=Turn.ORIGIN_API, turn=turn)
    Session.objects.filter(pk=session.pk).update(
        close_when_finished=enabled, close_when_finished_at=t.created_at - dt.timedelta(minutes=5))
    if said:
        _say(session, said)
    session.refresh_from_db()
    return session


def test_finished_closes_it_whatever_its_words(w):
    session = _plain(w)
    assert _settle(session).action == ownership.SETTLED
    assert session.status == Session.ARCHIVED and session.handoff_to_id is None


def test_the_same_words_unset_still_go_on_the_board(w):
    session = _plain(w, enabled=None)
    assert _settle(session).action == housekeeping.TO_BOARD


def test_set_to_stay_open_neither_sweep_closes_it(w):
    session = _plain(w, "All done.", enabled=False)
    row = _settle(session)
    assert row.action == housekeeping.LEFT_OPEN and "stay open" in row.why
    assert not Session.objects.filter(housekeeping.quiet_candidates_q(), pk=session.pk).exists()


def test_asks_goes_on_the_board_even_when_the_words_ask_nothing(w):
    session = _plain(w, "Here is the plan.", said="asks")
    assert _settle(session).action == housekeeping.TO_BOARD
    assert session.handoff_to is None


def test_nothing_said_never_closes_and_a_question_still_goes_on_the_board(w):
    row = _settle(_plain(w, "All done.", said=""))
    assert row.action == housekeeping.LEFT_OPEN and "not said it finished" in row.why
    assert _settle(_plain(w, said="")).action == housekeeping.TO_BOARD


def test_finished_said_in_an_earlier_turn_does_not_count(w):
    session = _plain(w, "All done.")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, prompt="more", status=Turn.DONE,
                        initiator_kind="system", idempotency_key=uuid.uuid4().hex)
    assert _settle(session).action == housekeeping.LEFT_OPEN


def test_an_earlier_turn_that_says_finished_late_does_not_close_the_newer_ones_work(w):
    session = _plain(w, "All done.", said="")
    first = staleness.driving_turns_of(session).get()
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, prompt="more", status=Turn.DONE,
                        initiator_kind="system", idempotency_key=uuid.uuid4().hex)
    Session.objects.filter(pk=session.pk).update(handback="finished", handback_at=timezone.now())
    Turn.objects.filter(pk=first.pk).update(handback="finished")
    session.refresh_from_db()
    assert _settle(session).action == housekeeping.LEFT_OPEN


def test_only_the_session_made_for_a_turn_takes_its_setting(w):
    turn = Turn.objects.create(agent=w["hal"], origin=Turn.ORIGIN_API, prompt="go", status=Turn.RUNNING,
                               close_when_finished=True, idempotency_key=uuid.uuid4().hex)
    made = Session.objects.create(workspace=w["ws"], agent=w["hal"])
    assert close_policy.adopt_from_turn(made, turn) and made.close_when_finished is True
    theirs = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"])
    Session.objects.filter(pk=theirs.pk).update(created_at=turn.created_at - dt.timedelta(minutes=1))
    theirs.refresh_from_db()
    assert not close_policy.adopt_from_turn(theirs, turn)
    theirs.refresh_from_db()
    assert theirs.close_when_finished is None


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.QUEUED, Turn.RUNNING])
def test_a_turn_that_is_not_done_keeps_it_open(w, status):
    assert _settle(_plain(w, status=status)).action == housekeeping.LEFT_OPEN


def test_an_open_child_keeps_it_open(w):
    session = _plain(w)
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"], parent_session=session, ownership="managed")
    assert "still open" in _settle(session).why
    Session.objects.filter(pk=child.pk).update(status=Session.ARCHIVED)
    assert _settle(session).action == ownership.SETTLED


def _turn_by(session, person, via):
    t = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="and this?",
                            status=Turn.DONE, initiator_kind="user", initiator_user=person, initiator_via=via,
                            idempotency_key=uuid.uuid4().hex)
    _say(session, "finished")
    return t


def test_a_person_who_wrote_keeps_it_open_until_it_is_set_again(w):
    session = _plain(w)
    _turn_by(session, w["jj"], "chat")
    row = _settle(session)
    assert row.action == housekeeping.LEFT_OPEN and "a person wrote" in row.why
    r = _as(w["jj"]).post(f"/api/canopy-sessions/{session.pk}/close-when-finished", {"enabled": True},
                          content_type="application/json")
    assert r.status_code == 200 and r.json()["close_when_finished"] is True
    assert _settle(session).action == ownership.SETTLED


def test_a_line_typed_on_its_machine_is_a_person_writing(w):
    session = _plain(w)
    Message.objects.create(session=session, role=U, plaintext="also fix the docs", typed=True, turn_index=50)
    assert "a person wrote" in _settle(session).why


@pytest.mark.parametrize("via", ["fleet", "transfer", "report_back"])
def test_canopys_own_turns_naming_a_person_are_not_that_person_writing(w, via):
    session = _plain(w)
    _turn_by(session, w["jj"], via)
    assert _settle(session).action == ownership.SETTLED


# -- who may set it, and where -------------------------------------------------------

def test_a_starter_sets_it_and_cannot_name_the_work(w):
    r = _as(w["jj"]).post("/api/canopy-sessions/", {"agent_slug": "hal", "close_when_finished": True,
                                                   "work_kind": "readiness_drill", "work_ref": "x"},
                          content_type="application/json")
    session = Session.objects.get(pk=r.json()["id"])
    assert session.close_when_finished is True and session.close_when_finished_at and session.work_kind == ""


def test_the_message_a_session_begins_with_is_its_work_not_a_reply(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], close_when_finished=True,
                                     close_when_finished_at=timezone.now())
    _turn_by(session, w["jj"], "chat")
    assert _settle(session).action == ownership.SETTLED


def test_only_who_may_write_in_it_sets_it(w):
    session = _plain(w)
    r = _as(user("stranger")).post(f"/api/canopy-sessions/{session.pk}/close-when-finished", {"enabled": False},
                                   content_type="application/json")
    assert r.status_code in (403, 404)
    session.refresh_from_db()
    assert session.close_when_finished is True


def test_the_info_panel_says_what_it_waits_for(w):
    session = _plain(w, "All done.", said="")
    Session.objects.filter(pk=session.pk).update(created_by=w["jj"])
    got = _as(w["jj"]).get(f"/api/canopy-sessions/{session.pk}/info").json()["closing"]
    assert got["enabled"] is True and "not said it finished" in got["now"]


# -- a fix of a finding --------------------------------------------------------------

@pytest.fixture()
def brain(monkeypatch):
    out = brain_world()
    login = user("ada-login")
    member(login, out["ws"], WorkspaceMembership.ADMIN)
    out["ada"] = Agent.objects.create(slug="ada", name="Ada", workspace=out["ws"], owner=out["owner"], user=login)
    out["sys"].operators.set([out["ada"]])
    out["finding"] = BrainOutput.objects.create(capability=out["sys"], kind="finding", workspace=out["ws"],
                                                subject_type="system", subject="acme", title="Cards resurface", body={})
    out["pr"] = fix_done.MERGED
    monkeypatch.setattr(fix_done, "_ask_github", lambda repo, number: out["pr"])
    from django.core.cache import cache
    cache.clear()
    return out


def _fix(b, purpose=fixes.FIX, words=REPORT, said="finished"):
    r = logged_in(b["owner"]).post(f"/api/w/acme/brain/outputs/{b['finding'].pk}/fix", {"purpose": purpose},
                                   content_type="application/json")
    session = Session.objects.get(pk=r.json()["session_id"])
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE, finished_at=timezone.now())
    Message.objects.create(session=session, role=A, plaintext=words,
                           turn_index=90 + session.messages.count())
    if said:
        _say(session, said)
    return session


def _done(b, **body):
    return logged_in(b["owner"]).post(f"/api/w/acme/brain/outputs/{b['finding'].pk}/status",
                                      {"status": "done", "refs": [PR], **body}, content_type="application/json")


def test_a_shipped_fix_closes_its_own_conversation(brain):
    session = _fix(brain)
    assert session.close_when_finished is True
    assert "accepted, not done" in _settle(session).why
    assert _done(brain).status_code == 200
    assert _settle(session).action == ownership.SETTLED


@override_settings(SESSION_SETTLE_ENABLED=True)
def test_marking_it_done_later_closes_the_conversation_then(brain, django_capture_on_commit_callbacks):
    session = _fix(brain)
    with django_capture_on_commit_callbacks(execute=True):
        _done(brain)
    session.refresh_from_db()
    assert session.status == Session.ARCHIVED


@pytest.mark.parametrize("state", [fix_done.OPEN, fix_done.CLOSED])
def test_a_pull_request_that_did_not_merge_keeps_it_open(brain, state):
    brain["pr"] = state
    session = _fix(brain)
    _done(brain)
    assert "pull request" in _settle(session).why and session.status != Session.ARCHIVED


def test_a_repository_canopy_cannot_read_is_taken_on_the_agents_word(brain):
    brain["pr"] = fix_done.UNKNOWN
    session = _fix(brain)
    _done(brain)
    assert _settle(session).action == ownership.SETTLED


def test_done_with_nothing_that_fixed_it_keeps_it_open(brain):
    session = _fix(brain)
    _done(brain, refs=[])
    assert "nothing says what fixed it" in _settle(session).why


def test_a_fix_that_asks_stays_open_in_the_list_of_who_pressed_the_button_and_asking_again_starts_over(brain):
    session = _fix(brain, said="asks")
    row = _settle(session)
    assert row.action == housekeeping.LEFT_OPEN and brain["owner"].email in row.why and session.handoff_to is None
    again = _fix(brain)
    assert again.pk == session.pk
    _done(brain)
    assert _settle(session).action == ownership.SETTLED


def test_a_check_never_closes_itself(brain):
    assert _fix(brain, purpose=fixes.CHECK).close_when_finished is None
    assert _fix(brain).close_when_finished is True
    assert _fix(brain, purpose=fixes.CHECK).close_when_finished is None     # asked in the fix's own conversation


def test_the_button_and_the_brief_say_so(brain):
    plan = logged_in(brain["owner"]).get(f"/api/w/acme/brain/outputs/{brain['finding'].pk}/fix").json()
    assert "closes itself" in plan["what_happens"]
    assert "set_handback" in plan["brief"] and "worth_knowing" in plan["brief"]
    assert "closes itself" not in plan["check"]["what_happens"] and "set_handback" not in plan["check"]["brief"]


def test_the_fixers_one_line_is_kept_on_the_finding(brain):
    _fix(brain)
    got = _done(brain, worth_knowing="Kept one\nexception.").json()
    assert got["body"]["worth_knowing"] == "Kept one exception."
    r = logged_in(brain["owner"]).post(f"/api/w/acme/brain/outputs/{brain['finding'].pk}/status",
                                       {"status": "open", "worth_knowing": "x"}, content_type="application/json")
    assert r.status_code == 422


def test_the_fixers_line_is_corrected_on_a_finding_already_done(brain):
    _fix(brain)
    _done(brain, worth_knowing="Two chats still move at once.")
    got = _done(brain, worth_knowing="Nothing is left.").json()
    assert got["body"]["worth_knowing"] == "Nothing is left."
    assert _done(brain).json()["body"]["worth_knowing"] == "Nothing is left."       # leaving it out keeps it


# -- a readiness check -----------------------------------------------------------------

def _drill(w, outcome, words="Reported."):
    """A check, its session made by the runner as in life, and its report."""
    [drill] = drills.start_drill(w["box"], [w["hal"]])
    session = session_sync._thread_session(w["hal"], "", w["ws"], f"hal:{drill.turn_id}", runner=w["box"],
                                           turn=drill.turn)
    session_sync.link_turn_session(drill.turn, session)
    session.refresh_from_db()
    if words:
        Message.objects.create(session=session, role=A, plaintext=words, turn_index=1)
    if outcome:
        drills.report_drill(drill, outcome=outcome, summary="s")
    Turn.objects.filter(pk=drill.turn_id).update(status=Turn.DONE, finished_at=timezone.now())
    return session


@pytest.mark.parametrize("outcome", [RunnerDrill.OUTCOME_PASS, RunnerDrill.OUTCOME_WARN])
def test_a_check_that_found_the_agent_can_work_closes_its_session_with_no_handback(w, outcome):
    session = _drill(w, outcome, words="Reported. Want me to look at the warning?")
    assert session.close_when_finished is True and session.work_kind == drills.WORK
    assert _settle(session).action == ownership.SETTLED


@pytest.mark.parametrize("outcome", [RunnerDrill.OUTCOME_FAIL, None])
def test_a_check_that_failed_or_never_reported_stays_open(w, outcome):
    session = _drill(w, outcome, words="It failed. Can you check the token?")       # a check is nobody's to answer
    assert _settle(session).action == housekeeping.LEFT_OPEN and session.status != Session.ARCHIVED
    assert session.handoff_to_id is None


def test_a_newer_checks_pass_does_not_close_the_older_ones_session(w):
    old = _drill(w, RunnerDrill.OUTCOME_FAIL)
    new = _drill(w, RunnerDrill.OUTCOME_PASS)
    assert _settle(old).action == housekeeping.LEFT_OPEN
    assert _settle(new).action == ownership.SETTLED


def test_a_turn_never_changes_a_session_another_turn_drove(w):
    session, _t = _session(w, ((U, "go"), (A, "ok")))
    turn, _ = services.enqueue_turn(agent=w["hal"], origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex,
                                    prompt="x", closing=close_policy.Setting(True))
    Turn.objects.filter(pk=turn.pk).update(canopy_session=session)
    assert close_policy.adopt_from_turn(session, turn) is False
