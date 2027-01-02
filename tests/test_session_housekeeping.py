"""Session housekeeping by hand (apps/canopy_sessions/housekeeping.py): the orphan reaper's
manual trigger and kill switch, the turn-end settle of unattended sessions, stale-handoff
nudges, and who may run them.

Every trigger's dry run returns rows and changes nothing; a real run acts and logs who; a
paused sweep's clock does nothing and a run that would act is 409; the settle closes only
what is clearly done, has a question put on the board and leaves doubt open; a settled
conversation still reopens when someone writes to it; a handoff is nudged once.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.agents.models import AgentTask
from apps.canopy_sessions import access, ask_on_board, housekeeping, judging, ownership
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionOwnershipEvent
from apps.harness import runner_requirements as rr
from apps.harness import session_sync, sweeps
from apps.harness.models import AgentSchedule, Runner, RunnerAdmin, RunnerEnrollment, Turn
from apps.harness.turn_close import close_turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _managed_child, _orphan, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w  # the shared fixture (tests/fixtures/session_ownership.py)


def _post(client, path, body):
    return client.post(f"/api/canopy-sessions/{path}", body, content_type="application/json")


@pytest.fixture
def ada_operates(w):
    """Ada's login administers the box serving the workspace — the readiness-drill gate."""
    RunnerAdmin.objects.create(runner=w["box"], user=w["ada_login"], granted_by=w["jj"])
    RunnerEnrollment.objects.get_or_create(runner=w["box"], workspace=w["ws"])
    return pat_client(w["ada_login"])


# --- who may run them ------------------------------------------------------------

@pytest.mark.parametrize("path,body", [
    ("reaper/run", {"dry_run": True}), ("settle/run", {"dry_run": True}),
    ("handoff-nudges/run", {"dry_run": True}), ("reaper/state", {"enabled": False, "reason": "x"}),
    ("settle/state", {"enabled": False, "reason": "x"}),
])
def test_a_non_operator_is_refused(w, path, body):
    r = _post(_as(w["mate"]), path, body)  # an editor, administering no runner
    assert r.status_code == 403, r.content
    assert r.json()["error"] == ownership.NOT_OPERATOR
    assert _as(w["mate"]).get("/api/canopy-sessions/reaper/state").status_code == 403
    assert housekeeping.is_on(housekeeping.REAPER)


def test_a_runner_admin_and_a_workspace_admin_may(w, ada_operates):
    assert _post(ada_operates, "reaper/run", {"dry_run": True}).status_code == 200
    assert _post(_as(w["jj"]), "reaper/run", {"dry_run": True}).status_code == 200  # owner ⊇ admin


def test_dry_run_is_required_on_the_api(w):
    assert _post(_as(w["jj"]), "reaper/run", {}).status_code == 422


# --- the reaper by hand ------------------------------------------------------------

def test_reaper_dry_run_returns_rows_and_changes_nothing(w, ada_operates):
    child = _orphan(w)
    r = _post(ada_operates, "reaper/run", {"dry_run": True})
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["dry_run"] is True and body["counts"] == {"reaped": 1, "needs_judgment": 0, "closed_quiet": 0}
    row = body["rows"][0]
    assert (row["id"], row["action"], row["agent"]) == (str(child.pk), "reaped", "hal")
    assert set(row) == {"id", "title", "agent", "action", "why"}
    child.refresh_from_db()
    assert (child.status, child.reap_state, child.reaped_at) == (Session.ACTIVE, "", None)
    assert not child.ownership_events.exclude(kind="created").exists()


def test_reaper_apply_acts_and_logs_the_caller(w, ada_operates):
    child = _orphan(w)
    r = _post(ada_operates, "reaper/run", {"dry_run": False, "session_ids": [str(child.pk)]})
    assert r.json()["counts"]["reaped"] == 1
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, "reaped") and child.reaped_at
    assert ownership.log_of(child)[-1]["actor"] == "ada"
    # The audit: ?reap_state=reaped windows on when it was reaped, not its (old) activity.
    since = (timezone.now() - timedelta(minutes=5)).isoformat()
    listed = _as(w["jj"]).get("/api/canopy-sessions/", {"reap_state": "reaped", "since": since, "state": "all"})
    assert [s["id"] for s in listed.json()] == [str(child.pk)]


def test_a_reaped_child_somebody_reopened_is_left_until_it_is_worked_in_again(w, ada_operates):
    from apps.canopy_sessions import control

    child = _orphan(w)
    named = {"dry_run": False, "session_ids": [str(child.pk)]}
    assert _post(ada_operates, "reaper/run", named).json()["counts"]["reaped"] == 1
    child.refresh_from_db()
    assert control.unarchive_session(child, user=w["jj"])
    assert _post(ada_operates, "reaper/run", named).json()["counts"]["reaped"] == 0
    child.refresh_from_db()
    assert child.status == Session.ACTIVE


def test_ignore_ttl_takes_a_fresh_orphan(w, ada_operates):
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    plain = _post(ada_operates, "reaper/run", {"dry_run": True}).json()
    assert plain["rows"] == []
    now = _post(ada_operates, "reaper/run", {"dry_run": True, "ignore_ttl": True}).json()
    assert [r["id"] for r in now["rows"]] == [str(child.pk)]


def test_a_named_session_the_reaper_passes_over_says_why(w, ada_operates):
    # The smoke's step g: a dry run on a managed child whose parent turn is still running
    # used to answer with no rows at all, which read as a broken reaper.
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.RUNNING)
    body = _post(ada_operates, "reaper/run",
                 {"dry_run": True, "ignore_ttl": True, "session_ids": [str(child.pk)]}).json()
    assert [(r["id"], r["action"]) for r in body["rows"]] == [(str(child.pk), "skipped")]
    assert "parent turn is still" in body["rows"][0]["why"]
    # Unnamed sessions are never listed as skipped: the plain sweep answer is unchanged.
    assert _post(ada_operates, "reaper/run", {"dry_run": True, "ignore_ttl": True}).json()["rows"] == []
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "")


def test_the_clock_logs_system_reaper(w):
    child = _orphan(w)
    sweeps.reap_orphan_sessions()
    child.refresh_from_db()
    assert child.reap_state == "reaped"
    assert ownership.log_of(child)[-1]["actor"] == "system:reaper"


def test_a_paused_reaper_blocks_the_tick_and_an_apply(w, ada_operates):
    child = _orphan(w)
    r = _post(ada_operates, "reaper/state", {"enabled": False, "reason": "first week: watching"})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert r.json()["changed_by"] == "ada@dimagi-ai.com" and r.json()["reason"] == "first week: watching"
    sweeps.reap_orphan_sessions()
    child.refresh_from_db()
    assert child.reap_state == ""
    refused = _post(ada_operates, "reaper/run", {"dry_run": False})
    assert refused.status_code == 409 and refused.json()["error"] == ownership.REAPER_PAUSED
    assert _post(ada_operates, "reaper/run", {"dry_run": True}).json()["counts"]["reaped"] == 1
    _post(ada_operates, "reaper/state", {"enabled": True, "reason": "ok"})
    sweeps.reap_orphan_sessions()
    child.refresh_from_db()
    assert child.reap_state == "reaped"


# --- the long-quiet close ------------------------------------------------------------

@pytest.fixture
def cloud(w):
    return Runner.objects.create(name="cloud-ec2-live", kind=Runner.CLOUD, owner=w["jj"], workspace=w["ws"],
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now())


def _quiet(w, cloud, *, days=4, mode="manual", status=Turn.DONE, metadata=None, **binding):
    """A session a cloud runner holds whose one manual-mode turn ended `days` ago — open only
    because of `manual_turn`."""
    then = timezone.now() - timedelta(days=days)
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="hal: manual", metadata=metadata or {})
    t = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_API, prompt="go", status=status,
                            turn_mode=mode, initiator_kind="system", claimed_by=cloud,
                            finished_at=then if status in Turn.TERMINAL else None,
                            idempotency_key=uuid.uuid4().hex)
    Message.objects.create(session=s, role=Message.USER, plaintext="go", typed=True, turn_index=0)
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext="Done.", turn_index=1)
    Message.objects.filter(session=s).update(created_at=then)
    Session.objects.filter(pk=s.pk).update(created_at=then)
    Turn.objects.filter(pk=t.pk).update(created_at=then)
    RunnerBinding.objects.create(session=s, runner=cloud, session_key=f"c-{s.pk}", **binding)
    return s


def test_a_long_quiet_manual_session_is_closed_and_a_fresh_one_kept(w, cloud):
    old, fresh = _quiet(w, cloud, days=4), _quiet(w, cloud, days=2)
    dry = _post(_as(w["jj"]), "reaper/run", {"dry_run": True}).json()
    assert [(r["id"], r["action"]) for r in dry["rows"]] == [(str(old.pk), "closed_quiet")]
    assert dry["counts"]["closed_quiet"] == 1
    old.refresh_from_db()
    assert old.status == Session.ACTIVE
    sweeps.reap_orphan_sessions()
    old.refresh_from_db()
    fresh.refresh_from_db()
    assert (old.status, old.reap_state) == (Session.ARCHIVED, "reaped")
    assert old.messages.count() == 2  # its history is kept
    assert ownership.log_of(old)[-1]["actor"] == "system:reaper"
    assert fresh.status == Session.ACTIVE


@pytest.mark.parametrize("case", ["question", "needs_human", "queued", "handoff", "needs_judgment",
                                  "sensitive", "slack", "laptop"])
def test_what_waits_on_someone_or_is_protected_is_never_closed_quiet(w, cloud, case):
    kw = {}
    if case == "question":
        kw["pending_question"] = {"text": "Which repo?"}
    if case == "sensitive":
        kw["metadata"] = {rr.METADATA_KEY: [rr.SENSITIVE_DATA]}
    if case == "slack":
        kw["metadata"] = {"slack_thread": "T:C:1"}
    s = _quiet(w, cloud, **kw)
    if case == "needs_human":
        Turn.objects.filter(chat_session=s).update(status=Turn.NEEDS_HUMAN)
    if case == "queued":
        Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_API, prompt="again",
                            status=Turn.QUEUED, initiator_kind="system", idempotency_key=uuid.uuid4().hex)
        Turn.objects.filter(chat_session=s, status=Turn.QUEUED).update(
            created_at=timezone.now() - timedelta(days=20))
    if case == "handoff":
        Session.objects.filter(pk=s.pk).update(ownership=ownership.HANDOFF, handoff_to=w["jj"])
    if case == "needs_judgment":
        Session.objects.filter(pk=s.pk).update(reap_state=ownership.NEEDS_JUDGMENT)
    if case == "laptop":
        Runner.objects.filter(pk=cloud.pk).update(kind=Runner.EMDASH)
    assert housekeeping.close_quiet(dry_run=False) == []
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


def _handed_at_birth(s, *, to, by):
    s.ownership, s.handoff_to, s.handoff_reason = ownership.HANDOFF, to, "kept here for you to see"
    s.save()
    ownership.born(s, actor=by)


def test_a_quiet_session_someone_handed_to_themselves_is_closed(w, cloud):
    s = _quiet(w, cloud)
    _handed_at_birth(s, to=w["jj"], by=w["jj"])
    assert [r.session.pk for r in housekeeping.close_quiet(dry_run=False)] == [s.pk]
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED
    last = ownership.log_of(s)[-1]
    assert (last["kind"], last["from_ownership"]) == ("reaped", ownership.HANDOFF)


@pytest.mark.parametrize("case", ["by_an_agent", "from_a_card", "handed_again"])
def test_a_handoff_someone_else_asked_for_stays_open(w, cloud, case):
    s = _quiet(w, cloud)
    _handed_at_birth(s, to=w["jj"], by=None if case == "by_an_agent" else w["jj"])
    if case == "from_a_card":
        card = AgentTask.objects.create(agent=w["hal"], title="Approve the deploy")
        Turn.objects.filter(chat_session=s).update(raised_from_task=card)
    if case == "handed_again":
        ownership.log_event(s, SessionOwnershipEvent.HAND_OFF, before=ownership.HANDOFF, reason="your call")
    assert housekeeping.close_quiet(dry_run=False) == []
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


def test_the_default_is_72_hours():
    assert housekeeping.quiet_close_after() == timedelta(hours=72)


@override_settings(SESSION_QUIET_CLOSE_AFTER=24 * 3600)
def test_the_setting_moves_the_threshold(w, cloud):
    s = _quiet(w, cloud, days=2)
    assert [r.session.pk for r in housekeeping.close_quiet(dry_run=True)] == [s.pk]
    with override_settings(SESSION_QUIET_CLOSE_AFTER=0):
        assert housekeeping.close_quiet(dry_run=False) == []
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


def test_a_paused_reaper_closes_nothing_quiet(w, cloud):
    s = _quiet(w, cloud)
    housekeeping.set_state(housekeeping.REAPER, enabled=False, reason="watching", user=w["jj"])
    sweeps.reap_orphan_sessions()
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


# --- the turn-end settle ------------------------------------------------------------

def _unattended(w, *, reply="Report filed; nothing else to do.", status=Turn.DONE, slack=False,
                schedule_by=None, mode="auto", origin=Turn.ORIGIN_API, brain_run=False):
    meta = {"slack_thread": "T:C:1"} if slack else {}
    if brain_run:
        meta["brain_run"] = "7"
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="hal: nightly", metadata=meta)
    ref = {}
    if schedule_by is not None:
        sched = AgentSchedule.objects.create(agent=w["hal"], name="nightly", prompt="go", cron="0 1 * * *",
                                             created_by=schedule_by)
        ref = {"schedule_id": sched.pk}
    turn = Turn.objects.create(chat_session=s, origin=origin, prompt="go", status=status,
                               turn_mode=mode, initiator_kind="system", origin_ref=ref,
                               idempotency_key=uuid.uuid4().hex)
    Message.objects.create(session=s, role=Message.USER, plaintext="go", typed=True, turn_index=0)
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext=reply, turn_index=1)
    return s, turn


def test_settle_dry_run_changes_nothing_then_apply_archives(w):
    s, _ = _unattended(w)
    client = _as(w["jj"])
    dry = _post(client, "settle/run", {"dry_run": True}).json()
    assert [(r["id"], r["action"]) for r in dry["rows"]] == [(str(s.pk), "settled")]
    s.refresh_from_db()
    assert (s.status, s.reap_state) == (Session.ACTIVE, "")
    done = _post(client, "settle/run", {"dry_run": False}).json()
    assert done["counts"] == {"settled": 1}
    s.refresh_from_db()
    assert (s.status, s.reap_state) == (Session.ARCHIVED, "settled") and s.reaped_at
    assert s.ownership_events.get(kind="settled").actor == w["jj"]


def _asked_turn(s):
    """The one turn that asked the agent of `s` to put its question on the board."""
    return Turn.objects.get(chat_session=s, initiator_via=ask_on_board.VIA)


def _answers(s, reply):
    """The agent has done what it was asked, and said `reply`."""
    Turn.objects.filter(pk=_asked_turn(s).pk).update(status=Turn.DONE, claimed_at=timezone.now())
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext=reply, turn_index=50)


def _for(w, user):
    att = _as(user).get("/api/me/attention/").json()
    return att["now"] + att["quiet"]


@pytest.mark.parametrize("reply", ["CON-12 now asks it.", "Needs you: CON-12. Should I send it?"])
def test_a_finished_runs_question_goes_on_the_board_once_and_the_run_closes(w, reply):
    s, _ = _unattended(w, reply="Draft is ready.\nShould I send it to the partner?", schedule_by=w["mate"])
    assert [r.action for r in housekeeping.settle(dry_run=True)] == ["to_board"] and not Turn.objects.filter(
        initiator_via=ask_on_board.VIA).exists()
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["to_board"]
    turn = _asked_turn(s)
    assert "Should I send it to the partner?" in turn.prompt and turn.initiator_kind == "system"
    s.refresh_from_db()
    assert (s.status, s.ownership, s.handoff_to) == (Session.ACTIVE, "", None)
    assert _for(w, w["mate"]) == [] == _for(w, w["jj"])              # nobody was handed anything
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["left_open"]      # it is on its way
    _answers(s, reply)
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["settled"]
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED and _asked_turn(s)


def test_where_canopy_may_start_no_turn_it_files_the_card_itself(w, monkeypatch):
    monkeypatch.setattr(ask_on_board.pr_watches, "refusal", lambda *a: "its agent is paused")
    s, _ = _unattended(w, reply="Needs you: pick the budget rule.", schedule_by=w["mate"])
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["settled"]
    card = AgentTask.objects.get()
    assert (card.waiting_on_user, card.ask_is_open) == (w["mate"], True) and str(s.pk) in card.links[0]["url"]
    assert "budget" not in f"{card.title}{card.ask_body}" and s.title not in f"{card.title}{card.ask_body}"
    assert access.can_read(w["mate"], s)      # the board has more readers than the run; the one asked can open it
    assert [r["kind"] for r in _for(w, w["mate"])] == ["task"] and not Turn.objects.filter(initiator_via=ask_on_board.VIA)


def test_the_turn_that_asks_keeps_the_limits_of_the_run_it_follows(w):
    s, turn = _unattended(w, reply="Should I send it?")
    Turn.objects.filter(pk=turn.pk).update(origin_ref={"acts_as": "editor", "held_to_mode_of": str(turn.pk)})
    housekeeping.settle(dry_run=False)
    ref = _asked_turn(s).origin_ref
    assert (ref["acts_as"], ref["held_to_mode_of"]) == ("editor", str(turn.pk))


@pytest.mark.parametrize("mode,held", [("manual", True), ("auto", False)])
def test_the_turn_that_asks_is_as_reviewed_as_the_last_one(w, mode, held):
    s, turn = _unattended(w, reply="Should I send it?")
    Turn.objects.filter(pk=turn.pk).update(turn_mode=mode)
    assert ask_on_board.ask(s, "Should I send it?") == ""
    assert ("held_to_mode_of" in _asked_turn(s).origin_ref) is held


def test_nobody_is_asked_who_is_not_where_the_agents_board_is(w):
    s, _ = _unattended(w, reply="Should I send it?", schedule_by=w["mate"])
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["jj"])
    for who_ in (w["jj"], w["mate"]):
        WorkspaceMembership.objects.create(workspace=elsewhere, user=who_, role="editor")
    Session.objects.filter(pk=s.pk).update(workspace=elsewhere)
    WorkspaceMembership.objects.filter(workspace=w["ws"], user=w["mate"]).delete()
    s = Session.objects.get(pk=s.pk)
    assert housekeeping.person_asked(s) == w["jj"]      # the one who set it up cannot see that board


def test_a_run_with_limited_tools_is_followed_by_no_turn(w):
    s, turn = _unattended(w, reply="Should I send it?")
    Turn.objects.filter(pk=turn.pk).update(capability="read")
    assert ask_on_board.ask(s, "Should I send it?") == "it ran with limited tools"
    assert not Turn.objects.filter(initiator_via=ask_on_board.VIA).exists()


def test_a_run_a_person_wrote_in_is_left_open_when_it_asks(w):
    s, _ = _unattended(w, reply="Which file do you mean?")
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="that one", status=Turn.DONE,
                        initiator_kind="user", initiator_user=w["jj"], idempotency_key=uuid.uuid4().hex)
    row = housekeeping._put_on_board(s, "Which file do you mean?", closes=False, dry_run=False)
    assert row.action == "left_open" and not Turn.objects.filter(initiator_via=ask_on_board.VIA).exists()


def test_a_card_is_filed_for_a_run_whose_only_turns_are_news(w):
    s, turn = _unattended(w, reply="Should I send it?")
    Turn.objects.filter(pk=turn.pk).update(initiator_via="report_back")
    assert ask_on_board.file(s, w["jj"]) == ask_on_board.file(s, w["jj"])


def _report_comes_back(s, *, reply, index, via="report_back"):
    """A session `s` started reports back: canopy's turn in `s`, claimed now, and the agent's reply to it."""
    turn = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="REPORT BACK",
                               turn_mode="auto", status=Turn.DONE, initiator_kind="system", initiator_via=via,
                               claimed_at=timezone.now(), idempotency_key=uuid.uuid4().hex)
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext=reply, turn_index=index)
    return turn


def test_a_question_above_a_report_that_came_back_later_still_goes_on_the_board(w):
    s, _ = _unattended(w, reply="Swept.\nMay a failing check block the merge?", schedule_by=w["mate"])
    _report_comes_back(s, reply="The other session merged its fix. Nothing here needs you.", index=2)
    _report_comes_back(s, reply="It also closed its card.", index=3)
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["to_board"]
    assert "May a failing check block the merge?" in _asked_turn(s).prompt


@pytest.mark.parametrize("earlier,via", [
    ("Swept, all fine.", "report_back"),                       # nothing was asked
    ("May a failing check block the merge?", "schedule:1"),    # a later run, not news: its own words decide
])
def test_a_report_that_came_back_to_finished_work_closes_it(w, earlier, via):
    s, _ = _unattended(w, reply=earlier)
    _report_comes_back(s, reply="All merged.", index=2, via=via)
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["settled"]


def test_a_question_with_no_trigger_is_for_the_agents_owner(w):
    s, _ = _unattended(w, reply="Which repo did you mean?")
    assert housekeeping.person_asked(s) == w["jj"]


@pytest.mark.parametrize("kw", [{"status": Turn.FAILED}, {"reply": ""}])
def test_a_failed_or_unreadable_turn_is_left_open(w, kw):
    s, _ = _unattended(w, **kw)
    rows = housekeeping.settle(dry_run=False)
    assert [r.action for r in rows] == ["left_open"]
    s.refresh_from_db()
    assert (s.status, s.reap_state, s.ownership) == (Session.ACTIVE, "", "")


def test_a_classification_error_is_fail_safe(w, monkeypatch):
    s, _ = _unattended(w)

    def boom(*a, **kw):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(judging, "classify", boom)
    assert [r.action for r in housekeeping.settle(dry_run=False)] == ["left_open"]
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


@pytest.mark.parametrize("kw,why", [({"mode": "manual"}, "not unattended"),
                                    ({"origin": Turn.ORIGIN_CANOPY_WEB_CHAT}, "not unattended"),
                                    ({"slack": True}, "Slack thread"),
                                    ({"brain_run": True}, "learning run")])
def test_a_persons_conversation_or_a_slack_thread_is_never_settled(w, kw, why):
    s, _ = _unattended(w, **kw)
    assert housekeeping.settle(dry_run=False) == []
    r = _post(_as(w["jj"]), f"{s.pk}/settle", {"dry_run": False})
    assert r.status_code == 200, r.content
    [row] = r.json()["rows"]
    assert row["action"] == "skipped" and why in row["why"]
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


@override_settings(SESSION_SETTLE_ENABLED=True)
def test_a_turns_end_settles_its_session(w, django_capture_on_commit_callbacks):
    s, turn = _unattended(w, status=Turn.RUNNING)
    with django_capture_on_commit_callbacks(execute=True):
        close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])
    s.refresh_from_db()
    assert (s.status, s.reap_state) == (Session.ARCHIVED, "settled")


@pytest.mark.parametrize("paused,enabled", [(True, True), (False, False)])
def test_the_kill_switch_and_the_setting_stop_the_turn_end_settle(w, django_capture_on_commit_callbacks,
                                                                   paused, enabled):
    if paused:
        housekeeping.set_state(housekeeping.SETTLE, enabled=False, reason="hold", user=w["jj"])
    s, turn = _unattended(w, status=Turn.RUNNING)
    with override_settings(SESSION_SETTLE_ENABLED=enabled), django_capture_on_commit_callbacks(execute=True):
        close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])
        sweeps.settle_unattended_sessions()
    s.refresh_from_db()
    assert s.status == Session.ACTIVE
    if paused:
        r = _post(_as(w["jj"]), "settle/run", {"dry_run": False})
        assert r.status_code == 409 and r.json()["error"] == ownership.SETTLE_PAUSED
        assert _post(_as(w["jj"]), "settle/run", {"dry_run": True}).status_code == 200


# --- continuity: a settled conversation still takes the next message ------------------

def test_a_send_into_a_settled_session_reopens_it(w):
    from apps.canopy_sessions import send

    s, _ = _unattended(w)
    housekeeping.settle(dry_run=False)
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED
    send.send_message(session=s, text="one more thing", user=w["jj"])
    s.refresh_from_db()
    assert s.status == Session.ACTIVE


def test_new_mail_reopens_a_settled_work_session(w):
    s, _ = _unattended(w, origin=Turn.ORIGIN_EMAIL)
    housekeeping.settle(dry_run=False)
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED
    mail = Turn.objects.create(agent=w["hal"], canopy_session=s, origin=Turn.ORIGIN_EMAIL, prompt="re:", status=Turn.RUNNING,
                               idempotency_key=uuid.uuid4().hex)
    session_sync._reopen_for_mail(mail, s)
    s.refresh_from_db()
    assert s.status == Session.ACTIVE and Session.HAND_ARCHIVED_KEY not in (s.metadata or {})
    # Reopened, it may settle again once its next turn is done.
    assert Session.objects.filter(housekeeping.candidates_q(), pk=s.pk).exists()


# --- stale handoffs --------------------------------------------------------------------

def _stale_handoff(w):
    r = pat_client(w["ada_login"]).post("/api/canopy-sessions/", {
        "agent_slug": "hal", "title": "for mate", "ownership": "handoff", "handoff_to": "mate@dimagi.com",
        "handoff_reason": "mate owns the partner call",
        "parent": {"turn": str(w["turn"].pk), "session": str(w["parent"].pk)}}, content_type="application/json")
    assert r.status_code == 200, r.content
    s = Session.objects.get(pk=r.json()["id"])
    old = timezone.now() - timedelta(days=3)
    Session.objects.filter(pk=s.pk).update(created_at=old)
    SessionOwnershipEvent.objects.filter(session=s).update(at=old)
    return s


def test_a_stale_handoff_is_nudged_once(w, monkeypatch, django_capture_on_commit_callbacks):
    pushed = []
    monkeypatch.setattr("apps.push.services.send_to_user", lambda user, *a, **kw: pushed.append(user) or 1)
    s = _stale_handoff(w)
    client = _as(w["jj"])
    assert [x["id"] for x in client.get("/api/canopy-sessions/", {"handoff_stale": "true"}).json()] == [str(s.pk)]
    dry = _post(client, "handoff-nudges/run", {"dry_run": True}).json()
    assert [(r["id"], r["action"]) for r in dry["rows"]] == [(str(s.pk), "nudged")]
    assert not s.ownership_events.filter(kind="nudged").exists() and pushed == []
    with django_capture_on_commit_callbacks(execute=True):
        assert len(_post(client, "handoff-nudges/run", {"dry_run": False}).json()["rows"]) == 1
    assert pushed == [w["mate"]]
    assert s.ownership_events.filter(kind="nudged").count() == 1
    with django_capture_on_commit_callbacks(execute=True):
        assert _post(client, "handoff-nudges/run", {"dry_run": False}).json()["rows"] == []
        sweeps.nudge_stale_handoffs()
    assert pushed == [w["mate"]]
    # Its attention row rose to `now` with the nudge.
    att = _as(w["mate"]).get("/api/me/attention/").json()
    assert f"session_handoff:{s.pk}" in [r["key"] for r in att["now"]]


def test_a_touched_handoff_is_not_stale(w):
    s = _stale_handoff(w)
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="on it", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex)
    Turn.objects.filter(chat_session=s).update(created_at=timezone.now() - timedelta(days=2))
    assert housekeeping.nudge_stale_handoffs(dry_run=True) == []


# --- runners say which canopy they run ---------------------------------------------------

def test_the_runner_row_serves_its_canopy_version(w, monkeypatch):
    from apps.harness import canopy_release

    monkeypatch.setattr(canopy_release, "expected", lambda: "0.2.927")
    box = w["box"]
    box.health = {"checks": [], "canopy_version": "0.2.920", "canopy_plugin_version": "0.2.927"}
    box.save(update_fields=["health"])
    rows = _as(w["jj"]).get("/api/harness/runners/").json()
    row = next(r for r in rows if r["id"] == str(box.pk))
    assert (row["canopy_version"], row["canopy_plugin_version"], row["canopy_behind"]) == \
        ("0.2.920", "0.2.927", True)
    box.health = {"checks": []}
    box.save(update_fields=["health"])
    row = next(r for r in _as(w["jj"]).get("/api/harness/runners/").json() if r["id"] == str(box.pk))
    assert (row["canopy_version"], row["canopy_behind"]) == (None, None)


def test_the_runner_row_says_when_it_cannot_write_the_vaults_rsa_copies(w, settings):
    """The owner sees it on the box's own row (`canopy_release.rsa_writer`), not only a superuser."""
    settings.CRYPTO_REFUSE_DOWNGRADE = True
    box = w["box"]
    now = timezone.now().isoformat()

    def row(health):
        box.health = {"checks": [], "received_at": now, **health}
        box.save(update_fields=["health"])
        return _as(w["jj"]).get(f"/api/harness/runners/{box.pk}/").json()["crypto_behind"]

    assert row({"canopy_version": "0.2.989"}) is None
    old = row({"canopy_version": "0.2.950"})
    assert (old["state"], old["blocks"], old["guard_on"], old["min_cli"]) == ("behind", True, True, "0.2.989")
    assert "canopy update" in old["note"]
    none = row({"canopy_plugin_version": "0.2.1021"})
    assert (none["state"], none["blocks"]) == ("no_cli", False)


# --- what counts as asking a person ----------------------------------------------------

@pytest.mark.parametrize("reply", [
    "Done the sweep.\n\n⏸ Session paused — waiting on you for: approval of the four CI nudges.",
    "Report below.\n\nFizzy needs your yes to push the calendar-command fix.",
    "Drafted the reply to Hal; it is unsent until you approve it.",
    "The correction email is drafted but not sent.",
    "Shall I go ahead?",
    "**Waiting on you**\n- your call on CCC-108",
    "I sent nothing.\n\nFor Eva's owner: update the DIM-427 card, waiting on Amie's check.",
    "You can choose between two options:\n1. Accept these figures.\n2. Rebuild first.",
])
def test_a_reply_that_waits_on_a_person_asks_something(reply):
    assert judging.asks_something(reply), reply
    assert judging.asking_line(reply)


@pytest.mark.parametrize("reply", [
    "All done, PR merged.",
    "Turn complete.\n\nWaiting on you: nothing.\nDecisions: none",
    "✅ Session complete — safe to close. Nothing needs you.",
    "Posted the digest to #ds. No approvals pending.",
    "It was already done, so nothing is left to do here and nothing needs your decision.",
    "The change is merged. Nothing here needs you.\n\n- **Standing approval:** Otto wrote the setting down as "
    "approval for this one action.\n- **Not tested yet:** the next update is the first real test.",
])
def test_a_finished_report_asks_nothing(reply):
    assert not judging.asks_something(reply), reply


_LONG = "\n- Fixed one more thing, merged and live." * 60


@pytest.mark.parametrize("reply,why", [
    (f"Done.\n\n**Needs you**\n1. Pick the budget rule for ACE.\n2. Name the reviewer.{_LONG}",
     "Needs you: 1. Pick the budget rule for ACE. 2. Name the reviewer."),
    (f"**Needs you:** the budget rule for ACE.{_LONG}", "Needs you: the budget rule for ACE."),
    ("Needs you: (Sam):\n- Pick the budget rule.\n- Name the reviewer.",
     "Needs you: (Sam): - Pick the budget rule. - Name the reviewer."),
])
def test_a_needs_you_line_at_the_top_of_a_long_report_is_the_ask(reply, why):
    assert judging.asks_something(reply)
    assert judging.asking_line(reply) == why


@pytest.mark.parametrize("reply", [
    f"**Needs you:** nothing.{_LONG}", f"**Needs you**\nNothing today.{_LONG}", f"Needs you: none{_LONG}",
])
def test_a_needs_you_line_that_names_nothing_asks_nothing(reply):
    assert not judging.asks_something(reply)


@pytest.mark.parametrize("reply", [
    "Nothing here needs you.\n\nShall I send it?",
    "Nothing needs you today.\n\n- Fizzy needs your yes to push the fix.",
    "Nothing needs you except this:\n- Approve the four CI nudges.",
    "Nothing else needs you.\n- Approve the four CI nudges.",
])
def test_a_reply_that_says_nothing_needs_you_and_still_asks_is_an_ask(reply):
    assert judging.asks_something(reply), reply


def test_the_waiting_line_is_the_handoff_reason():
    reply = "Summary of work.\n\n⏸ Session paused — waiting on you for: approval to send the reply above."
    assert "approval to send the reply above" in judging.asking_line(reply)


def test_a_reply_with_several_owner_lines_hands_over_all_of_them_first_first():
    reply = ("No reply was sent, and the question is unanswered.\n\n"
             "For Eva's owner: otto@dimagi.ai wants the dashboard source; decide whether to share it, and reply.\n\n"
             "For Eva's owner: confined turns need a way to read and reply on SES threads, which is a canopy fix.\n\n"
             "**Status: blocked. Nothing was sent.**")
    why = judging.asking_line(reply)
    assert why.startswith("For Eva's owner: otto@dimagi.ai wants the dashboard source")
    assert "SES threads" in why and len(why) <= ownership.REASON_MAX
    one = "Done.\n\nFor Eva's owner: give Otto read access?"
    assert judging.asking_line(one) == "For Eva's owner: give Otto read access?"


def test_the_reason_is_the_strongest_asking_line_not_the_last():
    reply = ("- Pre-send review ran on FR-0023 and fixed the quote.\n"
             "⏸ Session paused — waiting on you for: approval of the FR-0023 plan.\n"
             "- Skill self-check: it now checks for a live approval before `start`.")
    assert "approval of the FR-0023 plan" in judging.asking_line(reply)


def test_a_line_cut_by_the_tail_window_is_never_the_reason():
    reply = "x" * (judging.ASK_TAIL + 10) + " needs your approval mid-cut\n" + "Done. Shall I send it?"
    assert judging.asking_line(reply).startswith("Done. Shall I send it?")


def test_a_heading_reason_carries_the_ask_under_it():
    reply = "Turn done.\n\n**Needs your go**\n- Approve FR-0024 triage and plan v1 (drafts parked).\n- Nothing else."
    assert "Approve FR-0024 triage" in judging.asking_line(reply)


def test_a_learning_run_that_asks_something_is_never_handed_to_anyone(w):
    """A run's conversation is read by no one (`apps.brain.runs`), and closes by itself."""
    s, _ = _unattended(w, reply="Which repo did you mean?", brain_run=True)
    assert housekeeping.settle(dry_run=False) == []
    s.refresh_from_db()
    assert (s.ownership, s.handoff_to, s.participants.exists()) == ("", None, False)
