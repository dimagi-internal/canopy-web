"""A turn that repeats another, or goes on with it, is refused whatever the first one was (`harness/repeat.py`): an
agent's report stays that agent's words, and what a reviewed turn asked for stays under review."""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.canopy_sessions import carry_on, handoff, staleness
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import act_as, repeat, turn_mode
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from apps.host_grants import host_grants, kept_questions
from apps.slack import offline
from apps.slack import services as slack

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
    from apps.canopy_sessions.models import HandoffArchive, SessionHandoff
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


# --- every place that starts a turn out of another one ---------------------------------------

STARTS = {"enqueue_turn", "send_from", "send_message", "_send"}
COPIES = {"initiator_kind", "initiator_via", "initiator_assurance", "initiator_user", "initiator_contact",
          "initiator_agent", "origin_ref", "prompt"}
KEEPS = {"again", "as_run"}
#: These start a turn for another one's asker, or with its words, and take its limits along.
REPEATS = {
    "apps/agent_tasks/services.py::_nudge", "apps/approvals/act_as_news.py::_tell",
    "apps/canopy_sessions/carry_on.py::_here", "apps/canopy_sessions/carry_on.py::as_run",
    "apps/canopy_sessions/handoff.py::_launch", "apps/host_grants/kept_questions.py::_ask_one",
    "apps/slack/services.py::_requeue_stranded", "apps/slack/services.py::_send",
}
#: These do not, and why.
NOT_A_REPEAT = {
    "apps/canopy_sessions/child_failed.py::_tell_parent": "canopy's own news, from canopy (`initiator.system`)",
    "apps/canopy_sessions/handoff.py::_initiator_from": "reads back what `_initiator_fields` kept, the writer included",
    "apps/canopy_sessions/lineage_api.py::report_back_to_parent": "a report, marked with the agent that wrote it",
    "apps/harness/api_turns.py::enqueue_turn": "a caller's payload, not a turn",
    "apps/harness/channels/email.py::arrive": "mail that has just come in",
    "apps/harness/dispatch.py::dispatch": "an approved item's own work order",
    "apps/harness/mailbox_trigger.py::_start": "a trigger's prompt",
    "apps/harness/triggers.py::initiator": "a trigger firing",
}


def _uses(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        called = {getattr(c.func, "attr", getattr(c.func, "id", "")) for c in ast.walk(node) if isinstance(c, ast.Call)}
        read = {a.attr for a in ast.walk(node) if isinstance(a, ast.Attribute) and isinstance(a.ctx, ast.Load)} & COPIES
        yield node.name, called, read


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
