"""A turn that repeats another, or goes on with it, is refused whatever the first one was (`harness/repeat.py`): an
agent's report stays that agent's words, and what a reviewed turn asked for stays under review."""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions import carry_on, handoff, placement, staleness
from apps.canopy_sessions.models import RunnerBinding, Session, SessionHandoff
from apps.harness import act_as, repeat, turn_mode
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from apps.host_grants import host_grants, kept_questions
from apps.slack import offline
from apps.slack import services as slack

from tests.fixtures.turns import box_login
from tests.token_helpers import bearer_headers

from .test_act_as_you_on_canopy import _chat_turn, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
EVA = {"name": "Eva", "agent": "eva"}
LIMITS = {who.WRITTEN_BY: EVA, turn_mode.HELD_TO: "an-earlier-turn", "acts_as": "viewer"}


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


def _limited(w, **changes):  # noqa: F811
    """A report of Eva's in jj's chat with Hal, held to an earlier turn's review and in a lower role."""
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE, created_by=w["jj"])
    turn = _chat_turn(w, session)
    Turn.objects.filter(pk=turn.pk).update(**{"origin_ref": dict(LIMITS), **changes})
    turn.refresh_from_db()
    return session, turn


def _end(turn, status=Turn.DONE):
    Turn.objects.filter(pk=turn.pk).update(status=status, finished_at=timezone.now())


def _limits(turn) -> dict:
    return {k: turn.origin_ref.get(k) for k in LIMITS}


def _asked_after_approval(w, turn, monkeypatch):  # noqa: F811
    grant = SimpleNamespace(user_id=w["jj"].pk, app=None)
    monkeypatch.setattr(host_grants, "lookup", lambda *a, **k: SimpleNamespace(grant=grant))
    assert kept_questions.keep(str(turn.pk))
    _end(turn)
    assert kept_questions.ask_again(grant) == 1
    return Turn.objects.filter(chat_session=turn.chat_session).order_by("-created_at").first()


def test_a_kept_question_asked_again_keeps_them(w, monkeypatch):  # noqa: F811
    _session, turn = _limited(w)
    again = _asked_after_approval(w, turn, monkeypatch)
    assert again.pk != turn.pk and _limits(again) == LIMITS
    assert turn_mode.for_turn(again).mode == turn_mode.MANUAL
    assert not act_as.attended_by(again, w["jj"], live=False)


def test_a_persons_own_kept_question_is_still_theirs(w, monkeypatch):  # noqa: F811
    _session, turn = _limited(w, origin_ref={})
    again = _asked_after_approval(w, turn, monkeypatch)
    assert who.written_by(again) is None and act_as.attended_by(again, w["jj"], live=False)


def test_a_turn_moved_off_a_dead_machine_from_slack_keeps_them(w):  # noqa: F811
    session, turn = _limited(w, origin=Turn.ORIGIN_SLACK)
    Runner.objects.filter(pk=w["box"].pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=2))
    _closed, [again] = slack._requeue_stranded(session, w["jj"], "slack:T1")
    assert _limits(again) == LIMITS and again.initiator_via == "slack:T1"


def test_work_taken_offline_in_slack_keeps_them(w, monkeypatch):  # noqa: F811
    """`offline.take_offline` hands `_send` the turn it was asked in."""
    session, turn = _limited(w)
    assert "out_of=origin_turn" in Path(offline.__file__).read_text()
    for name in ("_remember_location", "_log_identity", "refusal_message", "installation_for"):
        monkeypatch.setattr(slack, name, lambda *a, **k: None)
    principal = slack.Principal(user=w["jj"], assurance=who.SLACK_LINKED)
    inbound = slack.Inbound(team_id="T1", channel_id="D1", slack_user_id="U1", text="go on", ts="1.2")
    slack._send(session, True, w["hal"], principal, "go on", inbound, out_of=turn)
    again = Turn.objects.filter(chat_session=session).exclude(pk=turn.pk).get()
    assert _limits(again) == LIMITS


def test_a_turn_carried_on_after_a_cut_keeps_them(w):  # noqa: F811
    session, turn = _limited(w)
    _end(turn, Turn.FAILED)
    assert _limits(carry_on.after_cut_off(session, turn, ref={})) == LIMITS


def test_canopy_carrying_on_a_persons_turn_is_not_that_person_speaking(w):  # noqa: F811
    session, turn = _limited(w, origin_ref={})
    _end(turn, Turn.FAILED)
    again = carry_on.after_cut_off(session, turn, ref={})
    assert who.written_by(again) == who.BY_CANOPY and not act_as.attended_by(again, w["jj"], live=False)
    # Their work all the same: they wait for it, so a fault in it is still picked up and told to them.
    assert Turn.objects.filter(staleness.person_turn_q(), pk=again.pk).exists()


def test_work_of_nobodys_carried_on_is_still_not_a_persons(w):  # noqa: F811
    for changes in ({}, {"origin_ref": {who.WRITTEN_BY: who.BY_CANOPY}, "initiator_via": "act_as_approved"}):
        session, turn = _limited(w, **changes)
        _end(turn, Turn.FAILED)
        again = carry_on.after_cut_off(session, turn, ref={})
        assert not Turn.objects.filter(staleness.person_turn_q(), pk=again.pk).exists()


@pytest.mark.parametrize("sent_by", ["a late restore", "late clones"])
def test_a_turn_canopy_writes_for_a_handoff_is_not_that_person_speaking(w, sent_by, monkeypatch):  # noqa: F811
    from apps.canopy_sessions.models import HandoffArchive
    from apps.harness.models import RunnerLeave

    session, turn = _limited(w)
    _end(turn)
    RunnerBinding.objects.create(session=session, runner=w["box"], session_key="k")
    asked = who.for_user(w["jj"], via="transfer", assurance=who.SESSION)
    h = SessionHandoff.objects.create(session=session, source_runner=w["box"], target_runner=w["box"],
                                      requested_by=w["jj"], initiator=handoff._initiator_fields(asked),
                                      capture_status=SessionHandoff.CAPTURED)
    monkeypatch.setattr(HandoffArchive.objects, "filter", lambda **k: SimpleNamespace(exists=lambda: True))
    if sent_by == "a late restore":
        sent = handoff.restore_late(h, user=w["jj"], initiator=asked)
    else:
        SessionHandoff.objects.filter(pk=h.pk).update(close_status=SessionHandoff.KEPT,
                                                      restore_status=SessionHandoff.MISMATCH)
        RunnerLeave.objects.create(runner=w["box"], started_by=w["jj"])
        monkeypatch.setattr(handoff, "clones_on_their_way", lambda h: True)
        assert handoff.fetch_late_clones() == 1
        sent = Turn.objects.filter(chat_session=session).order_by("-created_at").first()
    assert sent.initiator_user == w["jj"] and who.written_by(sent) == who.BY_CANOPY


def test_a_handoff_remembers_who_wrote_what_it_was_asked_with(w):  # noqa: F811
    asked = dataclasses.replace(who.for_user(w["jj"], via="transfer", assurance=who.SESSION), written_by=EVA)
    assert handoff._initiator_from(handoff._initiator_fields(asked), w["jj"]) == asked


def test_whoever_asks_for_the_repeat_never_clears_who_wrote_it(w):  # noqa: F811
    _session, turn = _limited(w)
    asker, held = repeat.again(turn, as_=who.for_user(w["col"], via="x", assurance=who.SESSION))
    assert asker.user == w["col"] and asker.written_by == EVA
    assert held == {turn_mode.HELD_TO: "an-earlier-turn", "acts_as": "viewer"}


@pytest.mark.parametrize("key", repeat.CANOPY_CARRIED)
def test_repeating_a_turn_canopy_wrote_before_it_was_marked_marks_it(w, key):  # noqa: F811
    _session, turn = _limited(w, origin_ref={key: "x"})
    assert repeat.again(turn)[0].written_by == who.BY_CANOPY


def test_a_move_is_not_the_person_speaking_and_is_still_their_work(w):  # noqa: F811
    session, turn = _limited(w, origin_ref={})
    _end(turn)
    RunnerBinding.objects.create(session=session, runner=w["box"], session_key="k")
    target = Runner.objects.create(name="box-2", kind=Runner.CLOUD, owner=w["jj"], workspace=w["ws"],
                                   host="box-2", capabilities={"sessions": True, "claude_code": True},
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    placement.transfer_session(session=session, placement=str(target.pk), brief="go on", user=w["jj"],
                               initiator=who.for_user(w["jj"], via="transfer", assurance=who.SESSION))
    h = SessionHandoff.objects.get(session=session)
    moved = h.turn or handoff.settle(h).turn
    assert who.written_by(moved) == who.BY_CANOPY and not act_as.attended_by(moved, w["jj"], live=False)
    assert Turn.objects.filter(staleness.person_turn_q(), pk=moved.pk).exists()


def test_a_close_out_neither_clears_nor_sets_what_canopy_decided(w):  # noqa: F811
    """The report is the agent's, `origin_ref` included."""
    session, turn = _limited(w)
    login = box_login(w, turn)
    said = dict.fromkeys(LIMITS) | {"on_behalf_of": {"user_id": w["col"].pk}, "kind": "huddle_round"}
    for session_id, named in (("c1", {"turn_id": str(turn.pk)}), ("c2", {})):
        sent = Client().post("/api/agents/hal/turns/", json.dumps({
            "cli_session_id": session_id, "title": "t", "origin_ref": said, **named}),
            content_type="application/json", **bearer_headers(login))
        assert sent.status_code in (200, 201), sent.content
    turn.refresh_from_db()
    assert turn.origin_ref == {**LIMITS, "kind": "huddle_round"}
    assert Turn.objects.get(cli_session_id="c2").origin_ref == {"kind": "huddle_round"}


# --- every place that starts a turn out of another one ---------------------------------------

STARTS = {"enqueue_turn", "send_from", "send_message", "_send"}
COPIES = {"initiator_kind", "initiator_via", "initiator_assurance", "initiator_user", "initiator_contact",
          "initiator_agent", "origin_ref", "prompt"}
KEEPS = {"again", "as_run"}
#: These start a turn for another one's asker, or with its words, and take its limits along.
REPEATS = {
    "apps/agent_tasks/services.py::_nudge", "apps/approvals/act_as_news.py::_tell",
    "apps/canopy_sessions/ask_on_board.py::ask",
    "apps/canopy_sessions/carry_on.py::_here", "apps/canopy_sessions/carry_on.py::as_run",
    "apps/canopy_sessions/handoff.py::_launch", "apps/host_grants/kept_questions.py::_ask_one",
    "apps/slack/services.py::_requeue_stranded", "apps/slack/services.py::_send",
}
#: These do not, and why.
NOT_A_REPEAT = {
    "apps/canopy_sessions/child_failed.py::_tell_parent": "canopy's own news, from canopy (`initiator.system`)",
    "apps/canopy_sessions/handoff.py::_initiator_from": "reads back what `_initiator_fields` kept, the writer included",
    "apps/canopy_sessions/handoff.py::prompt": "names the asker in the new words of a waiting turn, which stays the same turn",
    "apps/canopy_sessions/handoff.py::report_instead": "the same waiting turn, told to report only",
    "apps/canopy_sessions/lineage_api.py::report_back_to_parent": "a report, marked with the agent that wrote it",
    "apps/harness/api_turns.py::enqueue_turn": "a caller's payload, not a turn",
    "apps/harness/channels/email.py::arrive": "mail that has just come in",
    "apps/harness/dispatch.py::dispatch": "an approved item's own work order",
    "apps/harness/mailbox_trigger.py::_start": "a trigger's prompt",
    "apps/harness/triggers.py::initiator": "a trigger firing",
}


#: These write `origin_ref` on a turn that exists, or make a turn without `enqueue_turn`; each, and why nothing is lost.
WRITES_REF = {
    "apps/agents/proposals.py::propose_task": "a board task, not a turn",
    "apps/contacts/services.py::_scrub_contact_turns": "an erased contact's turns, with no words left to run",
    "apps/canopy_sessions/api_lifecycle.py::_the_mark_would_deliver": "a copy never saved, asked what a mark would do",
    "apps/canopy_sessions/content_deletion.py::_scrub_turns": "a deleted conversation takes no more turns",
    "apps/canopy_sessions/faults.py::_resume": "adds a key", "apps/canopy_sessions/faults.py::retry": "adds a key",
    "apps/canopy_sessions/handoff.py::report_instead": "adds a key inside `handoff`",
    "apps/harness/agent_report.py::upsert_turn": "the agent's keys, less NOT_THE_REPORTS",
    "apps/harness/channels/email.py::refused_email_turn": "a refused message, never run",
    "apps/harness/claim.py::claim_next_turn": "lowers the role",
    "apps/harness/dispatch_approval.py::give": "adds a key to a turn just made",
    "apps/harness/dispatch_approval.py::withdraw": "stops the yes it carries",
    "apps/harness/local_turns.py::open_turn": "the person's own local turn",
    "apps/harness/mail_coalesce.py::_fold_into": "adds a later message, which `person_wrote` then tells apart",
    "apps/harness/riders.py::delivered_late": "removes its own key", "apps/harness/riders.py::queue_again": "adds a key",
    "apps/harness/services.py::_apply_capability": "adds a key", "apps/harness/services.py::_back_in_queue": "adds a key",
    "apps/harness/services.py::enqueue_turn": "the one place turns are made",
    "apps/harness/services.py::finish_turn": "adds a key", "apps/harness/services.py::requeue_capped_session": "adds a key",
    "apps/host_grants/kept_questions.py::_ask_one": "removes its own key",
    "apps/host_grants/kept_questions.py::keep": "adds a key",
    "apps/retention/services.py::_scrub_turns": "removes `host_context`",
}


def _writes_ref(node) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute) and n.attr == "origin_ref" and isinstance(n.ctx, ast.Store):
            return True
        if (isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) and isinstance(n.slice, ast.Constant)
                and n.slice.value == "origin_ref"):
            return True
        if isinstance(n, ast.Call) and any(k.arg == "origin_ref" for k in n.keywords):
            name = getattr(n.func, "attr", getattr(n.func, "id", ""))
            if name in ("update", "back_in_queue") or ast.unparse(n.func) == "Turn.objects.create":
                return True
    return False


@pytest.mark.guard
def test_every_place_that_rewrites_a_turns_origin_is_listed():
    """`origin_ref` holds what a turn is refused, so whatever writes it says here why it takes none of that away."""
    root = Path(__file__).resolve().parents[1]
    found = {f"{p.relative_to(root).as_posix()}::{f.name}" for p in (root / "apps").rglob("*.py")
             if not {"tests", "migrations"} & set(p.parts)
             for f in ast.walk(ast.parse(p.read_text()))
             if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef) and _writes_ref(f)}
    assert found == set(WRITES_REF)


def _uses(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        called = {getattr(c.func, "attr", getattr(c.func, "id", "")) for c in ast.walk(node) if isinstance(c, ast.Call)}
        read = {a.attr for a in ast.walk(node) if isinstance(a, ast.Attribute) and isinstance(a.ctx, ast.Load)} & COPIES
        yield node.name, called, read


@pytest.mark.guard
def test_every_place_that_starts_a_turn_out_of_another_is_listed_and_keeps_its_limits():
    """One that copies a turn's asker or words by hand forgets what the turn was refused. Get both from
    `harness/repeat.py::again`, then list the function in REPEATS; or say in NOT_A_REPEAT what it is instead."""
    root = Path(__file__).resolve().parents[1]
    own = {"apps/harness/initiator.py", "apps/harness/repeat.py"}
    found = {}
    for path in sorted((root / "apps").rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if "/tests/" in name or "/migrations/" in name or name in own:
            continue
        for function, called, read in _uses(path):
            if (called & STARTS and read or "Initiator" in called or called & KEEPS and called & (STARTS | {"again"})
                    or called & {"for_user", "for_contact"} and read & {"initiator_assurance", "initiator_user"}):
                found[f"{name}::{function}"] = called
    assert set(found) == REPEATS | set(NOT_A_REPEAT)
    assert not [f for f in REPEATS if not found[f] & KEEPS]
