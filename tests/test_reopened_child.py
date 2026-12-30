"""A managed child that was closed, and that somebody then wrote in (apps/canopy_sessions/reopened.py): the
conversation that managed it hears nothing of that work until it takes the child up again, and the child is the
writer's to drive meanwhile."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.canopy_sessions import (
    child_failed,
    child_signals,
    close_review,
    control,
    faults,
    housekeeping,
    lineage_api,
    out_of_reach,
    ownership,
    reaper,
    reopened,
    session_state,
)
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.harness import act_as, caller_context
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from apps.harness.turn_close import close_turn
from apps.push import services as push
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w
J = "application/json"
MENU = {"question": "Which one?", "options": [{"number": 1, "label": "This"}, {"number": 2, "label": "That"}]}


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


def _worked(w):
    """A managed child that did one turn of work, its parent's turn over."""
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    SessionParticipant.objects.get_or_create(session=child, user=w["mate"], defaults={"role": "editor"})
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="build it", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["ada_login"])
    Message.objects.create(session=child, role=Message.USER, plaintext="build it", turn_index=0)
    Message.objects.create(session=child, role=Message.ASSISTANT, plaintext="Built and merged.", turn_index=1)
    return child


def _close(w, child, by="parent"):
    if by == "canopy":
        lineage_api.report_back(child, asker=w["jj"], summary="Built.", agent=w["hal"])
        assert [r.action for r in reaper.reap(session_ids=[child.pk])] == [ownership.REAPED]
    else:
        client = pat_client(w["ada_login"]) if by == "parent" else _as(w["mate"])
        assert client.post(f"/api/canopy-sessions/{child.pk}/close").json()["ok"] is True
    child = Session.objects.get(pk=child.pk)
    assert child.status == Session.ARCHIVED
    return child


def _write(client, child, text="one more thing", **headers):
    r = client.post(f"/api/canopy-sessions/{child.pk}/send", {"text": text}, content_type=J, **headers)
    assert r.status_code == 200, r.content
    return Turn.objects.get(pk=r.json()["turn_id"])


def _reopened(w, by="parent"):
    child = _close(w, _worked(w), by)
    turn = _write(_as(w["mate"]), child)
    return Session.objects.get(pk=child.pk), turn


def _from_parent(w):
    return {"HTTP_X_CANOPY_PARENT_SESSION": str(w["parent"].pk)}


def _end(capture, turn, status=Turn.DONE, reply="Here is your answer."):
    n = turn.chat_session.messages.count()
    Message.objects.create(session=turn.chat_session, role=Message.USER, plaintext=turn.prompt, turn_index=n)
    Message.objects.create(session=turn.chat_session, role=Message.ASSISTANT, plaintext=reply, turn_index=n + 1)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    turn.refresh_from_db()
    with capture(execute=True):
        assert close_turn(turn, status, reply, from_states=[Turn.RUNNING])


def _heard(w):
    """The live messages the parent conversation has been sent."""
    return Turn.objects.filter(chat_session=w["parent"]).exclude(pk=w["turn"].pk).exclude(status=Turn.CANCELLED)


@pytest.mark.parametrize("by", ["parent", "canopy", "another person"])
def test_the_parent_hears_nothing_when_somebody_writes_in_a_closed_child(w, by, django_capture_on_commit_callbacks):
    child, turn = _reopened(w, by)
    before = _heard(w).count()
    assert (child.status, child.ownership, child.reap_state) == (Session.ACTIVE, "managed", "")
    _end(django_capture_on_commit_callbacks, turn)
    child_signals.idle_tick()
    assert _heard(w).count() == before


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST])
def test_a_failed_turn_there_is_not_told(w, status, django_capture_on_commit_callbacks):
    _child, turn = _reopened(w)
    _end(django_capture_on_commit_callbacks, turn, status)
    assert not Turn.objects.filter(chat_session=w["parent"], initiator_via=child_failed.VIA).exists()


def test_a_question_an_answer_and_an_approval_there_are_not_told(w):
    child, _turn = _reopened(w)
    assert child_signals.tell_asked(child.pk, MENU) is None
    assert child_signals.tell_answered(child, w["mate"], menu=MENU, option=1) is None
    assert child_signals.tell_approval(child, key="k", title="Pay it", url="https://x/y") is None
    assert not _heard(w).exists()


def test_a_question_below_the_reopened_child_stops_there(w):
    child, _turn = _reopened(w)
    below = Session.objects.create(workspace=w["ws"], agent=w["ada"], created_by=w["ada_login"], ownership="managed",
                                   parent_session=child, parent_turn=w["turn"], owner_agent=w["hal"])
    SessionParticipant.objects.get_or_create(session=child, user=w["jj"], defaults={"role": "editor"})
    told = child_signals.tell_approval(below, key="k", title="Pay it", url="https://x/y")
    assert told.chat_session_id == child.pk


@pytest.mark.parametrize("kind", ["progress", "blocked", "decided", "final"])
def test_its_agents_own_report_is_refused_and_says_what_to_do(w, kind):
    child, turn = _reopened(w)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    r = pat_client(w["hal"].user).post("/api/canopy-sessions/lineage/report-back", {
        "turn_id": str(turn.pk), "summary": "did it", "kind": kind}, content_type=J)
    assert r.status_code == 409 and "Answer whoever wrote" in r.json()["detail"]
    child.refresh_from_db()
    assert child.reported_back_at is None and child.blocked_at is None and not _heard(w).exists()


def test_a_report_nobody_stands_behind_is_not_recorded_either(w, monkeypatch):
    child, turn = _reopened(w)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    monkeypatch.setattr(lineage_api, "report_person", lambda c: None)
    r = pat_client(w["hal"].user).post("/api/canopy-sessions/lineage/report-back", {
        "turn_id": str(turn.pk), "summary": "did it"}, content_type=J)
    assert r.status_code == 409


def test_a_closing_summary_there_is_not_relayed(w, django_capture_on_commit_callbacks):
    _child, turn = _reopened(w)
    Turn.objects.filter(pk=turn.pk).update(reported_at=timezone.now(), report_title="Done", report_summary="Did it.")
    turn.refresh_from_db()
    _end(django_capture_on_commit_callbacks, turn)
    assert not _heard(w).exists()


def test_a_person_may_still_report_it_themselves(w):
    child, _turn = _reopened(w)
    assert lineage_api.report_back(child, asker=w["jj"], summary="worth knowing").chat_session_id == w["parent"].pk


def test_what_it_did_before_the_close_is_no_news_after_it(w):
    child = _close(w, _worked(w))
    control.unarchive_session(child)
    child_signals.idle_tick()
    assert not _heard(w).exists()


def test_canopys_own_message_in_it_does_not_give_it_back_to_the_parent(w):
    child, _turn = _reopened(w)
    child_failed.send_paths.send_from(
        "canopy", session=child, user=w["ada_login"], runner_requirements=(), chat_surface=False, text="it failed",
        initiator=who.system(via=child_failed.VIA, accountable=w["ada_login"]), client_id="x")
    assert reopened.by_others(child)


@pytest.mark.parametrize("how", ["review", "runner"])
def test_every_way_a_person_closes_it_counts(w, how):
    child = _worked(w)
    if how == "review":
        SessionParticipant.objects.filter(session=child, user=w["mate"]).update(role="owner")
        assert close_review.close(w["mate"], [str(child.pk)])["closed"] == 1
    else:
        RunnerBinding.objects.create(session=child, runner=w["box"], session_key="k", live_seen_at=timezone.now(),
                                     reported_at=timezone.now())
        r = _as(w["jj"]).post(f"/api/harness/runners/{w['box'].pk}/sessions/{child.pk}/close")
        assert r.json()["ok"] is True, r.content
    _write(_as(w["mate"]), child)
    assert reopened.by_others(Session.objects.get(pk=child.pk))


@pytest.mark.parametrize("route", ["close", "archive"])
def test_closing_one_already_gone_from_its_machine_counts_once(w, route, django_capture_on_commit_callbacks):
    child = _worked(w)
    Session.objects.filter(pk=child.pk).update(status=Session.ARCHIVED)     # its box's report: no close is logged
    for _ in range(2):
        r = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/{route}")
        assert r.status_code == 200, r.content
    assert child.ownership_events.filter(kind="closed").count() == 1
    turn = _write(_as(w["mate"]), child)
    _end(django_capture_on_commit_callbacks, turn)
    assert not _heard(w).exists()


def test_closing_one_the_reaper_closed_adds_no_second_close(w):
    child = _close(w, _worked(w), "canopy")
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/close").json()["reason"] == "already_closed"
    assert not child.ownership_events.filter(kind="closed").exists()


def test_the_close_of_a_gone_child_in_a_workspace_the_managing_agent_is_not_in_counts(w, monkeypatch):
    child = _worked(w)
    Session.objects.filter(pk=child.pk).update(status=Session.ARCHIVED)
    monkeypatch.setattr(out_of_reach, "is_out_of_reach", lambda child: True)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/close").json()["reason"] == "already_closed"
    _write(_as(w["mate"]), child)
    assert reopened.by_others(Session.objects.get(pk=child.pk))


def test_gone_from_its_machine_again_after_the_parents_new_work_a_new_close_counts(w):
    child = _close(w, _worked(w))
    _write(pat_client(w["ada_login"]), child, **_from_parent(w))
    Session.objects.filter(pk=child.pk).update(status=Session.ARCHIVED)
    pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/close")
    _write(_as(w["mate"]), child)
    assert reopened.by_others(Session.objects.get(pk=child.pk))


# -- the parent takes it up again ------------------------------------------------------------

@pytest.mark.parametrize("somebody_wrote_first", [False, True])
def test_the_parent_writing_in_it_brings_the_reports_back(w, somebody_wrote_first, django_capture_on_commit_callbacks):
    child = _close(w, _worked(w), "canopy")
    if somebody_wrote_first:
        _end(django_capture_on_commit_callbacks, _write(_as(w["mate"]), child))
    before = _heard(w).count()
    turn = _write(pat_client(w["ada_login"]), child, "and the second part", **_from_parent(w))
    child.refresh_from_db()
    assert turn.parent_session_id == w["parent"].pk and not reopened.by_others(child)
    assert child.reap_state == ""       # judged again, as before
    _end(django_capture_on_commit_callbacks, turn)
    assert _heard(w).count() == before + 1
    assert child_signals.is_managing(w["parent"])


def test_new_work_named_as_coming_from_the_parents_turn_counts_too(w):
    child, _turn = _reopened(w)
    again = Turn.objects.create(canopy_session=w["parent"], agent=w["ada"], origin=Turn.ORIGIN_API, prompt="x",
                                status=Turn.RUNNING, idempotency_key=uuid.uuid4().hex)
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="more", parent_turn=again,
                        idempotency_key=uuid.uuid4().hex)
    assert not reopened.by_others(child)


def test_the_same_agent_writing_from_another_conversation_is_somebody_else(w):
    child = _close(w, _worked(w))
    other = Session.objects.create(workspace=w["ws"], agent=w["ada"], created_by=w["jj"])
    _write(pat_client(w["ada_login"]), child, HTTP_X_CANOPY_PARENT_SESSION=str(other.pk))
    assert reopened.by_others(Session.objects.get(pk=child.pk))


def test_closed_once_more_after_that_it_is_quiet_again(w):
    child = _close(w, _worked(w))
    _write(pat_client(w["ada_login"]), child, **_from_parent(w))
    child = _close(w, child)
    _write(_as(w["mate"]), child)
    assert reopened.by_others(Session.objects.get(pk=child.pk))


def test_handed_back_to_its_agent_it_reports_again(w):
    child, _turn = _reopened(w)
    for to in ("handoff", "managed"):
        r = _as(w["mate"]).post(f"/api/canopy-sessions/{child.pk}/ownership", {"ownership": to}, content_type=J)
        assert r.status_code == 200, r.content
    child.refresh_from_db()
    assert child.ownership == "managed" and not reopened.by_others(child)


def test_a_child_never_closed_reports_whoever_writes_in_it(w, django_capture_on_commit_callbacks):
    child = _worked(w)
    _end(django_capture_on_commit_callbacks, _write(_as(w["mate"]), child))
    assert _heard(w).count() == 1


def test_a_turn_cut_off_there_is_canopys_to_carry_on_as_in_the_writers_own_chat(w):
    child, turn = _reopened(w)
    assert faults.may_carry_on_here(child, turn)
    again = _write(pat_client(w["ada_login"]), child, **_from_parent(w))
    assert not faults.may_carry_on_here(child, again)


def test_its_agent_is_not_sent_to_the_parent_after_a_message_elsewhere(w):
    child, _turn = _reopened(w)
    other = Session.objects.create(workspace=w["ws"], agent=w["ada"], created_by=w["jj"])
    assert child_signals.side_send_note(child, other) == ""


# -- who looks after it ----------------------------------------------------------------------

def test_the_writer_sees_their_answer_and_the_parent_is_not_waiting_on_it(w, django_capture_on_commit_callbacks):
    child, turn = _reopened(w, "canopy")
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    parent = session_state.prime_children_working([w["parent"]])[0]
    assert parent._children_working == 0
    assert child_signals.children_of(parent) == [] and not child_signals.is_managing(parent)
    assert ownership.open_managed_children(w["turn"]) == 0
    _end(django_capture_on_commit_callbacks, turn)
    rows = {r["id"]: r for r in _as(w["mate"]).get("/api/canopy-sessions/?reply=true").json()}
    row = rows[str(child.pk)]
    assert row["last_reply"] == "Here is your answer."
    assert (row["attention"]["move"], row["feed_status"]) == ("yours", "waiting")


def test_its_agent_is_told_to_answer_whoever_wrote(w):
    child, turn = _reopened(w)
    turn = Turn.objects.select_related("chat_session").get(pk=turn.pk)
    env = caller_context.build(turn)
    assert "do not report back" in env["managed_child"]["report_back"]
    assert "report_back_to_parent" not in {t["name"] for t in env["situational_tools"]["tools"]}


def _quiet(child, **ago):
    then = timezone.now() - timedelta(**ago)
    Turn.objects.filter(chat_session=child).exclude(status=Turn.DONE).update(status=Turn.DONE)
    # Every row keeps its order: the close stays between the work and what was written after it.
    for i, row in enumerate(sorted([*Turn.objects.filter(chat_session=child), *child.ownership_events.all()],
                                   key=lambda r: getattr(r, "created_at", None) or r.at)):
        at = then + timedelta(seconds=i)
        fields = {"at": at} if hasattr(row, "at") else {"created_at": at, "finished_at": at}
        type(row).objects.filter(pk=row.pk).update(**fields)
    Message.objects.filter(session=child).update(created_at=then)
    Session.objects.filter(pk=child.pk).update(created_at=then)


def test_the_reaper_leaves_it_to_whoever_wrote_and_it_closes_when_long_quiet(w):
    child, _turn = _reopened(w, "canopy")
    Runner.objects.filter(pk=w["box"].pk).update(kind=Runner.CLOUD)
    RunnerBinding.objects.create(session=child, runner=w["box"], session_key="k")
    _quiet(child, hours=30)
    assert reopened.by_others(child)
    assert not reaper.orphans(Session.objects.filter(pk=child.pk)).exists()
    rows = housekeeping.run_reaper(dry_run=False, workspace_slugs=None, session_ids=[child.pk])
    assert [r.action for r in rows] == [housekeeping.SKIPPED] and "theirs" in rows[0].why
    _quiet(child, hours=100)
    rows = housekeeping.run_reaper(dry_run=False, workspace_slugs=None, session_ids=[child.pk])
    assert [r.action for r in rows] == [housekeeping.QUIET_CLOSED]


def _canopy_writes(w, child):
    return child_failed.send_paths.send_from(
        "canopy", session=child, user=w["jj"], runner_requirements=(), chat_surface=False, text="news",
        initiator=who.system(via="news", accountable=w["jj"]), client_id=uuid.uuid4().hex)[1]


@pytest.mark.parametrize("by", ["canopy", "parent"])
@pytest.mark.parametrize("writes", ["canopy", "another agent"])
def test_one_no_person_wrote_in_is_the_reapers_to_judge_and_still_quiet(w, by, writes):
    child = _close(w, _worked(w), by)
    if writes == "canopy":
        _canopy_writes(w, child)
    else:
        Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="and this", status=Turn.DONE,
                            idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["hal"].user)
        Session.objects.filter(pk=child.pk).update(status=Session.ACTIVE, reap_state="")
    Session.objects.filter(pk=child.pk, reported_back_at__isnull=False).update(
        reported_back_at=timezone.now() - timedelta(hours=31))
    Session.objects.filter(pk=child.pk, reaped_at__isnull=False).update(reaped_at=timezone.now() - timedelta(hours=31))
    child.refresh_from_db()
    assert reopened.by_others(child) and not reopened.taken_up(child)
    _quiet(child, hours=30)
    rows = housekeeping.run_reaper(dry_run=False, workspace_slugs=None, session_ids=[child.pk])
    assert [r.action for r in rows] == [ownership.NEEDS_JUDGMENT]


def test_a_persons_approval_there_counts_as_theirs_whoever_the_asking_turn_ran_for(w):
    child = _close(w, _worked(w))
    turn = _canopy_writes(w, child)
    assert not reopened.taken_up(child)
    Turn.objects.filter(pk=turn.pk).update(origin_ref={"written_by": who.BY_CANOPY, act_as.NEWS_OF: ["1"]})
    assert reopened.taken_up(child)


def test_one_a_person_wrote_in_as_well_is_theirs(w):
    child, _turn = _reopened(w, "canopy")
    _canopy_writes(w, child)
    _quiet(child, hours=30)
    assert reopened.taken_up(child) and reaper.reap(session_ids=[child.pk]) == []


@pytest.mark.parametrize("bound", [False, True])
def test_a_question_there_is_pushed_to_whoever_wrote(w, bound, monkeypatch):
    child, _turn = _reopened(w)
    if bound:
        RunnerBinding.objects.create(session=child, runner=w["box"], session_key="k")
    child = Session.objects.get(pk=child.pk)
    pushed = []
    monkeypatch.setattr(push, "send_to_user", lambda user, **kw: pushed.append(user) or 1)
    push.notify_session_question(child, MENU)
    assert pushed == [w["mate"]]


def test_a_writer_who_may_no_longer_open_it_is_not_pushed(w):
    child, _turn = _reopened(w)
    SessionParticipant.objects.filter(session=child, user=w["mate"]).delete()
    assert push._question_audience(Session.objects.get(pk=child.pk)) != w["mate"]


def test_a_writer_whose_account_is_off_is_not_pushed(w):
    child, _turn = _reopened(w)
    type(w["mate"]).objects.filter(pk=w["mate"].pk).update(is_active=False)
    assert push._question_audience(Session.objects.get(pk=child.pk)) != w["mate"]


def test_one_never_closed_asks_whom_it_asked_before(w):
    child = _worked(w)
    _write(_as(w["mate"]), child)
    assert push._question_audience(Session.objects.get(pk=child.pk)) != w["mate"]


def test_unarchiving_it_without_a_word_does_not_have_it_closed_again(w):
    child = _close(w, _worked(w), "canopy")
    control.unarchive_session(child)
    assert reaper.reap(session_ids=[child.pk]) == []
