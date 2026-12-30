"""A failed turn starts a debugger turn — and the brakes that keep it from looping.

See apps/harness/auto_debug.py. A failed turn (for example an ACE Slack turn that
ends "Couldn't confirm your message was delivered…") must not go unexamined.
"""
from __future__ import annotations

import datetime as dt
import itertools
import uuid
from unittest import mock

import pytest
from django.core import mail
from django.db.models import F
from django.test import override_settings
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert, AlertEvent
from apps.canopy_sessions.models import Session
from apps.events.models import Event
from apps.harness import auto_debug, claim, services, session_sync
from apps.harness import initiator as who
from apps.harness.models import FailureInvestigation, Runner, RunnerDrill, Turn, TurnEvent
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_member, a_user, a_workspace
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.built_once import built_once
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db

NOT_RECEIVED = (
    'Couldn\'t confirm your message was delivered. It was typed into the emdash session '
    '"{task}", but it hasn\'t shown up in that session\'s transcript, so it may or may not '
    'have arrived. Check the session before sending it again, so it doesn\'t land twice.'
)

_seq = itertools.count()

ws = pytest.fixture(a_workspace)


@pytest.fixture
def ada(ws):
    return looks_into_failures(Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=a_user()))


@built_once
def runner():
    return Runner.objects.create(name="haldimagi-mbp-cdp", kind=Runner.EMDASH, owner=a_member())


def _agent(ws, slug):
    return Agent.objects.get_or_create(slug=slug, defaults={"name": slug, "workspace": ws})[0]


def _fail(agent, runner, note, *, session_key=None, origin="slack", origin_ref=None):
    """A turn that ran (it has a session) and ended FAILED through finish_turn."""
    n = next(_seq)
    turn = Turn.objects.create(
        agent=agent, origin=origin, idempotency_key=f"t-{n}-{uuid.uuid4()}",
        status=Turn.RUNNING, claimed_by=runner, claimed_at=timezone.now(),
        session_key=session_key if session_key is not None else f"c-{agent.slug}-slack-{4000 + n}",
        origin_ref=origin_ref or {},
    )
    return services.finish_turn(turn, status=Turn.FAILED, result_note=note)


def _debug_turns():
    return Turn.objects.filter(idempotency_key__startswith=auto_debug.KEY_PREFIX).order_by("created_at")


def _finish_debug_turns(status=Turn.DONE):
    """Let the debugger's queued turns end, so the next one is not blocked behind
    the one-executing-turn-per-agent rule (irrelevant here, but realistic)."""
    for t in _debug_turns().filter(status=Turn.QUEUED):
        Turn.objects.filter(pk=t.pk).update(status=status, finished_at=timezone.now())


# ---- the happy path ----------------------------------------------------------------


def test_a_failed_turn_triggers_the_debugger_with_a_self_contained_prompt(ada, ws, runner):
    ace = _agent(ws, "ace")
    failed = _fail(ace, runner, NOT_RECEIVED.format(task="c-ace-slack-4795"), session_key="c-ace-slack-4795")

    inv = FailureInvestigation.objects.get()
    assert inv.status == FailureInvestigation.OPEN and inv.occurrences == 1
    assert inv.agents == ["ace"] and inv.runners == ["haldimagi-mbp-cdp"]
    debug = _debug_turns().get()
    assert inv.debug_turn_id == debug.pk
    assert debug.agent_id == ada.pk and debug.origin == Turn.ORIGIN_API
    assert debug.idempotency_key == f"auto-debug:{inv.pk}:1"
    assert debug.origin_ref["auto_debug"] == inv.pk
    assert debug.initiator_kind == who.SYSTEM and debug.initiator_via == "auto-debug"
    assert debug.parent_turn_id == failed.pk

    first, *rest = debug.prompt.split("\n")
    assert first == f"/ada:debug-failure --investigation {inv.pk}"
    body = "\n".join(rest)
    for fact in (str(failed.pk), "Agent: ace", "Runner: haldimagi-mbp-cdp", "Origin: slack",
                 "c-ace-slack-4795", "Occurrences: 1", NOT_RECEIVED.format(task="c-ace-slack-4795"),
                 f"/w/{ws.slug}/agents/ace/turns", "do NOT call get_turn / read_turn_events"):
        assert fact in body, fact
    # The prompt carries the facts, so the debug turn need not open with get_turn on the failed turn.
    assert f"/api/harness/turns/{failed.pk}" not in body

    # Alert first: the failure IS an alert, held by the debugger — and silent.
    alert = Alert.objects.get(kind="turn_failure", subject_key=f"investigation:{inv.pk}")
    assert alert.status == Alert.OPEN and alert.handler_agent_id == ada.pk and alert.handler_user_id is None
    assert debug.origin_ref["alert"] == alert.pk and f"It is alert {alert.pk}, assigned to you" in body
    assert not alert.events.filter(kind=AlertEvent.NOTIFIED).exists()


@pytest.mark.parametrize("note, said", [
    ("Secret plans.\n\nturn ended: cancelled (the adapter's own: canopy sent no cancel)", "ACE run cut off"),
    (NOT_RECEIVED.format(task="c-1"), "ACE run may have missed a message"),
    ("Secret plans went wrong", "ACE run failed"),
])
def test_the_debug_session_is_named_for_the_investigation_without_quoting_the_note(ada, ws, runner, note, said):
    ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws)
    _fail(ace, runner, note)
    inv, debug = FailureInvestigation.objects.get(), _debug_turns().get()
    assert session_sync.turn_session_title(debug, debug.prompt) == f"Investigate #{inv.pk}: {said}"


def test_the_same_failure_on_other_agents_and_sessions_only_counts(ada, ws, runner):
    for slug in ("ace", "echo", "eva"):
        _fail(_agent(ws, slug), runner, NOT_RECEIVED.format(task=f"c-{slug}-slack-{uuid.uuid4().hex[:4]}"))

    inv = FailureInvestigation.objects.get()
    assert inv.occurrences == 3 and inv.agents == ["ace", "echo", "eva"]
    assert len(inv.turn_ids) == 3
    assert _debug_turns().count() == 1


def test_a_different_failure_is_a_different_investigation(ada, ws, runner):
    ace = _agent(ws, "ace")
    _fail(ace, runner, NOT_RECEIVED.format(task="c-1"))
    _fail(ace, runner, "emdash create failed: cannot connect to emdash CDP on 127.0.0.1:9223")
    assert FailureInvestigation.objects.count() == 2
    assert _debug_turns().count() == 2


def test_normalization_strips_ids_paths_numbers_and_names():
    a = auto_debug.normalize_note(
        "turn 22662f53-1111-2222-3333-444455556666 failed in /Users/jj/emdash/worktrees/x-y-1 "
        "on haldimagi-mbp-cdp after 3 tries: 'c-turn-4795' (sha 9f8e7d6)",
        known={"haldimagi-mbp-cdp": "<runner>"})
    b = auto_debug.normalize_note(
        "turn 0a1b2c3d-0000-0000-0000-000000000000 failed in /home/ubuntu/w/a-b-2 "
        "on cloud-ec2-1 after 12 tries: 'c-turn-1' (sha 1234abc)",
        known={"cloud-ec2-1": "<runner>"})
    assert a == b
    assert "hasn't" in auto_debug.normalize_note("it hasn't shown up in that session's transcript")


def test_one_fault_that_stops_many_turns_is_one_investigation():
    """The agent's own words come before "turn ended: …" and differ in every turn; so does
    the agent's name, which is not the start of "adapter"."""
    ended = "turn ended: cancelled (the adapter's own: canopy sent no cancel; adapter version unknown)"
    a = auto_debug.normalize_note(f"All 81 tests pass.\n\n{ended}", known={"ada": "<agent>"})
    b = auto_debug.normalize_note(f"Reading the logs.\nNext I'll look.\n\n{ended}", known={"hal": "<agent>"})
    assert a == b == auto_debug.normalize_note(ended)
    assert a != auto_debug.normalize_note("All 81 tests pass.\n\nturn ended: refusal (the model's own)")


def test_each_undelivered_cause_is_its_own_investigation():
    """The runner's "Couldn't confirm…" note ends with WHY recovery gave up
    (execute._NOT_RECEIVED_CAUSES). Different causes must not merge under one
    fingerprint; the cause sentence must survive normalization."""
    base = ("Couldn't confirm your message was delivered. It was typed into the emdash "
            "session \"c-can-you-share-live-urls-to-the-3218\", but it hasn't shown up in "
            "that session's transcript, so it may or may not have arrived. Check the session "
            "before sending it again, so it doesn't land twice.")
    covered = base + (" When the runner looked again, the session was showing something "
                      "other than its input box (a menu, a dialog or a scrolled view), so it "
                      "left it alone.")
    exhausted = base + " The runner sent it again and it still did not show up."
    fps = {auto_debug.fingerprint("failed", auto_debug.normalize_note(n))
           for n in (base, covered, exhausted)}
    assert len(fps) == 3


# ---- the skips -----------------------------------------------------------------------


def test_a_requeued_sessionless_failure_does_not_trigger(ada, ws, runner):
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="slack", idempotency_key="sessionless",
                               status=Turn.CLAIMED, claimed_by=runner, claimed_at=timezone.now())
    result = services.finish_turn(turn, status=Turn.FAILED, result_note="emdash create failed: boom")
    assert result.status == Turn.QUEUED
    assert not FailureInvestigation.objects.exists() and not _debug_turns().exists()


def test_a_drill_does_not_trigger(ada, ws, runner):
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="api", idempotency_key="drill",
                               status=Turn.RUNNING, claimed_by=runner, session_key="s-1")
    RunnerDrill.objects.create(runner=runner, agent=ace, turn=turn)
    services.finish_turn(turn, status=Turn.FAILED, result_note="auth expired")
    assert not FailureInvestigation.objects.exists()


@pytest.mark.parametrize("note", [
    "collision on session 'c-ace-1': cancelled by human; will retry",
    "cancelled by user (the agent had already stopped)",
    'You stopped the delivery: the emdash session "c-1" has unsent text sitting in its prompt, …',
    "not delivered — the agent is waiting on Do you want to proceed?",
    "not delivered — the agent is waiting on Which environment should I deploy to?",
])
def test_a_humans_stop_or_collision_does_not_trigger(ada, ws, runner, note):
    _fail(_agent(ws, "ace"), runner, note)
    assert not FailureInvestigation.objects.exists()


@pytest.mark.parametrize("note", [
    "You've hit your session limit · resets 2:30am (America/Denver)",
    "You've hit your limit\n\n[runner] every Claude credential on this box is exhausted "
    "(tried: subscription-1). This runner has paused itself until …",
])
def test_a_usage_cap_does_not_trigger(ada, ws, runner, note):
    """The runner parked itself until the reset; a debugger turn would only spend
    another box's tokens re-reading the cap."""
    _fail(_agent(ws, "ace"), runner, note)
    assert not FailureInvestigation.objects.exists()


def test_a_limit_that_is_not_a_claude_cap_still_triggers(ada, ws, runner):
    _fail(_agent(ws, "ace"), runner, "RecursionError: hit the recursion limit")
    assert FailureInvestigation.objects.exists()


def test_the_kill_switch(ada, ws, runner):
    with override_settings(CANOPY_AUTO_DEBUG=False):
        _fail(_agent(ws, "ace"), runner, "boom")
    assert not FailureInvestigation.objects.exists()


def test_no_debugger_agent_means_nothing_happens(ws, runner):
    _fail(_agent(ws, "ace"), runner, "boom")
    assert not FailureInvestigation.objects.exists() and not _debug_turns().exists()


def test_a_failure_outside_the_debuggers_workspace_tree_is_not_its_business(ada, runner):
    other = a_workspace("elsewhere")
    _fail(_agent(other, "stranger-bot"), runner, "boom")
    assert not FailureInvestigation.objects.exists()


def test_a_failed_debug_turn_never_spawns_another(ada, ws, runner):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    debug = _debug_turns().get()
    Turn.objects.filter(pk=debug.pk).update(status=Turn.RUNNING, claimed_by=runner, session_key="ada-1")
    debug.refresh_from_db()

    services.finish_turn(debug, status=Turn.FAILED, result_note="ada could not start: boom 2")

    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.DEBUGGER_FAILED
    assert _debug_turns().count() == 1
    assert FailureInvestigation.objects.count() == 1   # the debugger's failure is not a new one

    # A recurrence of the same fault only counts — it rides along later, never
    # retriggers on its own.
    _fail(_agent(ws, "ace"), runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.DEBUGGER_FAILED and inv.occurrences == 2
    assert _debug_turns().count() == 1

    # ...and it is reported in the next debug turn some other failure earns.
    _fail(_agent(ws, "ace"), runner, "a completely different failure")
    nxt = _debug_turns().last()
    assert f"investigation {inv.pk} [debug turn failed]" in nxt.prompt
    assert inv.pk in nxt.origin_ref["carries"]
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN and inv.debug_turn_id == nxt.pk


def test_finish_turn_still_finishes_when_the_hook_raises(ada, ws, runner):
    with mock.patch.object(auto_debug, "_on_turn_failed", side_effect=RuntimeError("bug")):
        result = _fail(_agent(ws, "ace"), runner, "boom")
    assert result.status == Turn.FAILED and result.finished_at is not None


# ---- recurrence after a fix -----------------------------------------------------------


def _alert(inv):
    return Alert.objects.get(kind="turn_failure", subject_key=f"investigation:{inv.pk}")


def _notified(inv) -> list[list[int]]:
    """Who each `notified` event on the investigation's alert reached."""
    return [e.payload["to"] for e in _alert(inv).events.filter(kind=AlertEvent.NOTIFIED)]


FIX = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"


def test_a_clean_fix_closes_the_alert_and_tells_nobody(ada, ws, runner, django_capture_on_commit_callbacks):
    """A clean alert -> ada fix -> resolved path notifies nobody. Failure (b)."""
    with django_capture_on_commit_callbacks(execute=True):
        _fail(_agent(ws, "ace"), runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note="the probe misread a usage cap", pr="https://github.com/x/y/pull/1",
                           merged=True)
    alert = _alert(inv)
    assert alert.status == Alert.RESOLVED and _notified(inv) == []
    resolved = alert.events.get(kind=AlertEvent.RESOLVED)
    assert resolved.payload["cause"] == "the probe misread a usage cap"
    assert resolved.payload["pr"] == "https://github.com/x/y/pull/1" and resolved.payload["merged"] is True
    assert resolved.payload["deploy"] == "no runner fix named"


def test_a_failure_that_comes_back_after_resolve_goes_to_a_person_with_no_turn(
        ada, ws, runner, django_capture_on_commit_callbacks):
    """A resolved investigation that comes back moments later must not start a
    second debug turn right after the first. Failure (a)."""
    ace = _agent(ws, "ace")
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note="restarted emdash")
        _finish_debug_turns()
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.ESCALATED and inv.handler_id == ada.owner_id
    assert inv.ask.startswith("ace has the same problem again, after it was fixed.")
    assert _debug_turns().count() == 1
    alert = _alert(inv)
    assert alert.status == Alert.OPEN and alert.handler_user_id == ada.owner_id and alert.handler_agent_id is None
    assert _notified(inv) == [[ada.owner_id]]

    # further recurrences only count — no turn, no second notification
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.ESCALATED and inv.occurrences == 3
    assert _debug_turns().count() == 1 and _notified(inv) == [[ada.owner_id]]


def test_a_recurrence_after_a_button_resolve_says_who_and_what_is_still_needed(
        ada, ws, runner, django_capture_on_commit_callbacks):
    """Investigation 38: the debugger handed budgy's Salesforce failure off with a
    clear ask; a person pressed Mark resolved; it came back on ACE, and the email
    said only "It came back after it was resolved: Resolved from the alert"."""
    budgy, ace = _agent(ws, "budgy"), _agent(ws, "ace")
    ask = "Budgy has no Salesforce access: attach the Salesforce vault to budgy, or tell the requester."
    with django_capture_on_commit_callbacks(execute=True):
        _fail(budgy, runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.hand_off(inv, ask=ask)
        auto_debug.resolve_from_alert(inv)
        _finish_debug_turns()
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.ESCALATED
    assert inv.ask == ("ace has the same problem again, because it was marked fixed without a fix. "
                       f"Still needed: {ask}")
    assert inv.agents == ["budgy", "ace"]

    # Resolved from the button again and back again: the ask is carried, never nested.
    with django_capture_on_commit_callbacks(execute=True):
        auto_debug.resolve_from_alert(inv)
        _fail(budgy, runner, "boom")
    inv.refresh_from_db()
    assert inv.ask == ("budgy has the same problem again, because it was marked fixed without a fix. "
                       f"Still needed: {ask}")
    assert inv.agents == ["ace", "budgy"]  # most recent last


@pytest.mark.parametrize("note", ["Resolved from the alert", "Marked resolved from the alert; nothing was fixed."])
def test_a_recurrence_after_a_button_resolve_with_no_ask_asks_for_the_cause(
        ada, ws, runner, note, django_capture_on_commit_callbacks):
    ace = _agent(ws, "ace")
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note=note)
        _finish_debug_turns()
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.ask.startswith("ace has the same problem again, because it was marked fixed without a fix. "
                              "Ask your agent to find the cause")
    assert "Resolved from the alert" not in inv.ask



def test_a_recurrence_after_a_real_resolve_says_it_is_happening_again(
        ada, ws, runner, django_capture_on_commit_callbacks):
    """Investigation 66: the recurrence mail quoted only the 14 Dec resolution, so on
    16 Dec its owner asked why they got "a message from a long time ago". It says the
    problem is back; the error and the old resolution stay on the investigation."""
    ace = _agent(ws, "ace")
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "first boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note="What happened on 14 Dec: the old story.")
        _finish_debug_turns()
        _fail(ace, runner, "first boom")
    inv.refresh_from_db()
    assert inv.ask == "ace has the same problem again, after it was fixed. Ask your agent to look for a different cause."
    assert "first boom" in inv.sample_note and "the old story" in inv.resolution_note


@pytest.mark.parametrize("ask,needed", [
    ("ace has the same problem again, after it was fixed. Ask your agent to look for a different cause.", ""),
    ("The same problem is back, after it was fixed. Ask your agent to look for a different cause.", ""),
    ("It was fixed, but it is happening again. Ask your agent to look for a different cause.", ""),
    ("ace has the same problem again, after it was fixed. Check that this is still done: It came back on ace (box) at "
     "20 Dec 13:07 UTC: an old error", ""),
    ("ace has the same problem again, because it was marked fixed without a fix. Still needed: Attach the vault.",
     "Attach the vault."),
    ("ace has the same problem again, after it was fixed. Check that this is still done: Sign Claude in.",
     "Sign Claude in."),
    ("Sign Claude in.", "Sign Claude in."),
])
def test_only_what_a_person_was_asked_to_do_is_carried_on(ask, needed):
    assert auto_debug._asked_of_person(ask) == needed


def test_a_recurrence_notice_is_not_kept_as_something_a_person_did(ada, ws, runner, django_capture_on_commit_callbacks):
    """The debugger closes a failure that had come back: the next repeat is the debugger's again, and nobody is sent
    the last recurrence's words as if they were news."""
    ace = _agent(ws, "ace")
    login = a_user("ada-login@dimagi.com")
    ada.user = login
    ada.save(update_fields=["user"])
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        inv.triggers = auto_debug.MAX_DEBUG_TURNS                      # spent: the repeat goes to a person
        inv.save(update_fields=["triggers"])
        auto_debug.resolve(inv, note="First fix.", by=login)
        _finish_debug_turns()
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.ESCALATED
    auto_debug.resolve(inv, note="Second fix.", by=login)
    inv.refresh_from_db()
    assert inv.resolution_note == "Second fix."
    inv.triggers = 1
    assert auto_debug._debugger_may_retry(inv)


@pytest.mark.parametrize("note,needed", [
    ("Fixed it. It needed: It came back on ace (box) at 21 Dec 07:05 UTC: an old error", ""),
    ("Fixed it. It needed: Sign Claude in.", "Sign Claude in."),
    ("Fixed it.", ""),
])
def test_a_note_stored_with_an_old_recurrence_notice_asks_nobody(ada, ws, note, needed):
    ada.user = login = a_user("ada-login@dimagi.com")
    ada.save(update_fields=["user"])
    inv = FailureInvestigation(workspace=ws, fingerprint="f", normalized_note="boom", triggers=1, resolved_by=login,
                               resolution_note=note)
    assert auto_debug._needed(inv) == needed
    assert auto_debug._debugger_may_retry(inv) is (needed == "")
    assert "It came back on" not in auto_debug._came_back_ask(inv, "ace")
    assert (needed or "different cause") in auto_debug._came_back_ask(inv, "ace")


def test_a_learning_runs_next_fault_is_the_debuggers_however_often(ada, ws, runner, django_capture_on_commit_callbacks):
    """One investigation holds every `tool` fault of the learning runs, so a new one never goes to a person as the last
    one failing again, not even once the debug turns of a single failure are spent or a person closed it."""
    turn = Turn.objects.create(agent=_agent(ws, "ace"), origin="api", idempotency_key="t-learn", status=Turn.DONE,
                               claimed_by=runner, claimed_at=timezone.now(), session_key="c-learn")
    with django_capture_on_commit_callbacks(execute=True):
        for n in range(auto_debug.MAX_DEBUG_TURNS + 2):
            inv = auto_debug.on_turn_troubled(turn, kind="learning-run:tool", note=f"fault {n}")
            assert inv.status == FailureInvestigation.OPEN and inv.handler is None, n
            assert f"fault {n}" in inv.debug_turn.prompt and "it goes to a person" not in inv.debug_turn.prompt
            _finish_debug_turns()
            Turn.objects.filter(pk=inv.debug_turn_id).update(
                created_at=timezone.now() - auto_debug.REPEAT_WINDOW - dt.timedelta(hours=1))
            inv.refresh_from_db()
            auto_debug.resolve(inv, note="Fixed. It needed: Sign Claude in.", by=a_member())
    assert inv.triggers == auto_debug.MAX_DEBUG_TURNS + 2


def _code(runner, sha, committed):
    Runner.objects.filter(pk=runner.pk).update(code_sha=sha, code_committed_at=int(committed.timestamp()))
    runner.refresh_from_db()


def test_a_recurrence_on_a_runner_without_the_fix_only_counts(ada, ws, runner, django_capture_on_commit_callbacks):
    """An investigation resolved "merged, NOT yet deployed" whose failure recurs on
    runner code without the fix must not be counted as "the fix did not hold".
    Failure (c)."""
    fixed_at = timezone.now() - dt.timedelta(hours=1)
    _code(runner, "1111111aaaa", fixed_at - dt.timedelta(days=2))   # older than the fix
    ace = _agent(ws, "ace")
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note="handle the dialog", fix_commit=FIX, fix_committed_at=fixed_at,
                           pr="#1965", merged=True)
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.PENDING_DEPLOY
    alert = _alert(inv)
    assert alert.status == Alert.OPEN and alert.handler_agent_id == ada.pk   # quiet, still the agent's
    assert alert.title.endswith("the fix is on its way")
    assert alert.details.startswith("Fix pending deploy for ace on haldimagi-mbp-cdp")

    _finish_debug_turns()
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.PENDING_DEPLOY and inv.occurrences == 2
    assert _debug_turns().count() == 1 and _notified(inv) == []

    # The box updates past the fix: the alert closes on the tick, by itself, silently.
    _code(runner, "2222222bbbb", fixed_at + dt.timedelta(minutes=5))
    from apps.harness.alerts import turn_failure as alerts_turn_failure

    alerts_turn_failure.reconcile(timezone.now())
    inv.refresh_from_db()
    alert.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED and alert.status == Alert.RESOLVED
    assert alert.events.get(kind=AlertEvent.RESOLVED).payload["deploy"] == "live on every runner it hit"
    assert _notified(inv) == []


def test_a_recurrence_on_a_runner_that_runs_the_fix_reopens_it_for_a_person(
        ada, ws, runner, django_capture_on_commit_callbacks):
    fixed_at = timezone.now() - dt.timedelta(hours=1)
    _code(runner, FIX, fixed_at)
    ace = _agent(ws, "ace")
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        auto_debug.resolve(inv, note="handle the dialog", fix_commit=FIX[:10], fix_committed_at=fixed_at)
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED and _alert(inv).status == Alert.RESOLVED

    _finish_debug_turns()
    with django_capture_on_commit_callbacks(execute=True):
        _fail(ace, runner, "boom")
    inv.refresh_from_db()
    alert = _alert(inv)
    assert inv.status == FailureInvestigation.ESCALATED and "It was fixed, but it is happening again" in inv.ask
    assert alert.status == Alert.OPEN and alert.handler_user_id == ada.owner_id   # the SAME alert, reopened
    assert Alert.objects.filter(kind="turn_failure").count() == 1
    assert _debug_turns().count() == 1 and _notified(inv) == [[ada.owner_id]]


def test_the_debuggers_own_fix_not_holding_gets_one_more_debug_turn_then_a_person(
        ada, ws, runner, django_capture_on_commit_callbacks):
    """Investigation 40: a second cause ended in the first one's words. Its owner was handed
    "the fix did not hold" and could do nothing with it."""
    login = a_user("ada@dimagi-ai.com")
    Agent.objects.filter(pk=ada.pk).update(user=login)
    fixed_at = timezone.now() - dt.timedelta(hours=1)
    _code(runner, FIX, fixed_at)
    ace = _agent(ws, "ace")

    def fail_and_fix(note):
        with django_capture_on_commit_callbacks(execute=True):
            _fail(ace, runner, "boom")
        inv = FailureInvestigation.objects.get()
        state = inv.status
        _finish_debug_turns()
        # Past REPEAT_WINDOW, each keeping its place: one shared time would leave their order open.
        _debug_turns().update(created_at=F("created_at") - dt.timedelta(hours=2))
        if state == FailureInvestigation.OPEN:
            auto_debug.resolve(inv, note=note, by=login, fix_commit=FIX, fix_committed_at=fixed_at, pr="#2808")
        return state

    assert fail_and_fix("the first cause") == FailureInvestigation.OPEN
    assert fail_and_fix("the second cause") == FailureInvestigation.OPEN
    first, second = _debug_turns()
    assert "it happened again" not in first.prompt and "starts one more debug turn" in first.prompt
    assert "the first cause" in second.prompt and "#2808" in second.prompt and "last debug turn" in second.prompt
    inv = FailureInvestigation.objects.get()
    assert _notified(inv) == []                     # no person heard of it while the debugger had it

    assert fail_and_fix("") == FailureInvestigation.ESCALATED
    inv.refresh_from_db()
    assert _debug_turns().count() == 2 and inv.handler_id == ada.owner_id and "happening again" in inv.ask


def test_the_debugger_hands_off_then_closes_it_once_the_person_fixed_it(
        ada, ws, runner, django_capture_on_commit_callbacks):
    ada_login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=ada_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=ada.pk).update(user=ada_login)
    with django_capture_on_commit_callbacks(execute=True):
        _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    c = _client(ada_login)
    base = f"/api/harness/failure-investigations/{inv.pk}"

    with django_capture_on_commit_callbacks(execute=True):
        r = c.post(f"{base}/hand-off", data={"ask": "Sign Claude back in on cloud-ec2-2.",
                                               "found": "Its login ran out."},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json()["found"] == "Its login ran out."
    # Asked again without it: what was found stays.
    again = c.post(f"{base}/hand-off", data={"ask": "Sign Claude back in on cloud-ec2-2."},
                   content_type="application/json")
    assert again.json()["found"] == "Its login ran out."
    # It is for a person too, so it is held to the same words.
    assert c.post(f"{base}/hand-off", data={"ask": "Sign in.", "found": "The stderr said so."},
                  content_type="application/json").status_code == 409
    assert r.json()["status"] == "escalated" and r.json()["ask"] == "Sign Claude back in on cloud-ec2-2."
    alert = _alert(inv)
    assert alert.status == Alert.OPEN and alert.handler_user_id == ada.owner_id
    assigned = alert.events.filter(kind=AlertEvent.ASSIGNED).order_by("at", "pk")
    assert [e.payload["agent"] for e in assigned] == ["ada", None]
    assert assigned.last().payload["ask"] == "Sign Claude back in on cloud-ec2-2."
    assert _notified(inv) == [[ada.owner_id]]

    # Once the person says they made the fix, the debugger closes it itself,
    # and its note keeps what the hand-off asked for.
    r = c.post(f"{base}/resolve", data={"note": "Checked: Claude is signed in on cloud-ec2-2.", "still_broken": ""},
               content_type="application/json")
    assert r.status_code == 200, r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED and _alert(inv).status == Alert.RESOLVED
    assert inv.found == ""
    assert inv.resolution_note == ("Checked: Claude is signed in on cloud-ec2-2. "
                                   "It needed: Sign Claude back in on cloud-ec2-2.")

    # If it comes back anyway, the person is told what was needed, not just the note.
    with django_capture_on_commit_callbacks(execute=True):
        _fail(_agent(ws, "ace"), runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.ESCALATED
    assert "still done: Sign Claude back in on cloud-ec2-2." in inv.ask


def test_a_hand_off_to_someone_who_cannot_handle_it_is_refused(ada, ws, runner):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    editor = a_user("editor@dimagi.com")
    WorkspaceMembership.objects.create(workspace=ws, user=editor, role=WorkspaceMembership.EDITOR)
    r = _client(ada.owner).post(f"/api/harness/failure-investigations/{inv.pk}/hand-off",
                                data={"ask": "look", "to": "editor@dimagi.com"},
                                content_type="application/json")
    assert r.status_code == 400, r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN


def test_a_failure_can_be_handed_to_the_owner_of_the_runner_it_was_on(ada, ws, runner):
    """Outside the debugger's workspace and not an admin anywhere. A runner the
    latest failure was NOT on does not count, and reading the investigation itself
    stays closed to them."""
    owner = a_user("owner@dimagi.com")
    child = Workspace.objects.create(slug="child", display_name="Child", created_by=ada.owner, parent=ws)
    WorkspaceMembership.objects.create(workspace=child, user=owner, role=WorkspaceMembership.EDITOR)
    Runner.objects.create(name="laptop", kind=Runner.EMDASH, host="y", workspace=child, status=Runner.ONLINE,
                          capabilities={}, owner=owner)
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()

    def hand():
        return _client(ada.owner).post(f"/api/harness/failure-investigations/{inv.pk}/hand-off",
                                       data={"ask": "Sign in to Claude.", "to": "owner@dimagi.com"},
                                       content_type="application/json")

    FailureInvestigation.objects.filter(pk=inv.pk).update(runners=["laptop", runner.name])
    assert hand().status_code == 400
    FailureInvestigation.objects.filter(pk=inv.pk).update(runners=[runner.name, "laptop"])
    r = hand()
    assert r.status_code == 200, r.content
    assert r.json()["handler_email"] == "owner@dimagi.com"
    assert _alert(inv).workspace_id == "child"
    assert _client(owner).get(f"/api/harness/failure-investigations/{inv.pk}").status_code == 404


def test_no_two_debug_turns_for_one_failure_inside_30_minutes(ada, ws, runner):
    """A held failure that already had a debug turn minutes ago waits it out."""
    ace = _agent(ws, "ace")
    _fail(ace, runner, "boom")
    inv = FailureInvestigation.objects.get()
    FailureInvestigation.objects.filter(pk=inv.pk).update(status=FailureInvestigation.HELD)
    _finish_debug_turns()
    _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.HELD and _debug_turns().count() == 1

    _debug_turns().update(created_at=timezone.now() - dt.timedelta(minutes=31))
    _fail(ace, runner, "boom")
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN and _debug_turns().count() == 2


def test_the_prompt_carries_the_runner_state_but_nothing_a_person_typed(ada, ws, runner):
    """Runner state decides most non-delivery causes: a signed-out login probe, a
    usage cap read as auth, the code sha for every deploy question. All of it is
    in the prompt."""
    from apps.harness.models import RunnerLogin

    Runner.objects.filter(pk=runner.pk).update(
        code_sha="abc1234def", ready=False, ready_note="Not logged in · Please run /login",
        paused=True, paused_note="jonathan's private reason", unpause_at=timezone.now() + dt.timedelta(hours=2))
    RunnerLogin.objects.create(runner=runner, key="default", kind=RunnerLogin.LOGIN, signed_in=False,
                               account="someone@dimagi.com", reported_at=timezone.now())
    with override_settings(RUNNER_CODE_SHA="fff9999eee"):
        _fail(_agent(ws, "ace"), runner, "boom")
    prompt = _debug_turns().get().prompt
    for fact in ("The failing runner", "ready=False (Not logged in · Please run /login)",
                 "paused: True until", "Code: abc1234def (expected fff9999eee; current: NO",
                 "Claude login default (login): signed_in=False"):
        assert fact in prompt, fact
    assert "private reason" not in prompt and "someone@dimagi.com" not in prompt
    snap = FailureInvestigation.objects.get().evidence
    assert snap["code_current"] is False and snap["logins"][0]["signed_in"] is False


# ---- the caps ---------------------------------------------------------------------------


@override_settings(CANOPY_AUTO_DEBUG_MAX_PER_HOUR=3, CANOPY_AUTO_DEBUG_MAX_PER_DAY=10)
def test_the_hourly_cap_holds_and_the_next_allowed_turn_carries_the_held(ada, ws, runner):
    ace = _agent(ws, "ace")
    for i in range(5):
        _fail(ace, runner, f"distinct failure kind {'xyz'[i % 3] * (i + 1)}")
    assert _debug_turns().count() == 3
    held = list(FailureInvestigation.objects.filter(status=FailureInvestigation.HELD))
    assert len(held) == 2 and all(h.debug_turn_id is None for h in held)
    assert Event.objects.filter(source="harness.auto_debug", kind="auto_debug.held").count() == 2

    # an hour later the window allows again: the next failure's turn carries them
    an_hour_ago = timezone.now() - dt.timedelta(hours=1, minutes=1)
    _debug_turns().update(created_at=an_hour_ago)
    _fail(ace, runner, "yet another kind of failure")
    nxt = _debug_turns().last()
    assert _debug_turns().count() == 4
    for h in held:
        assert f"investigation {h.pk} [held]" in nxt.prompt
        h.refresh_from_db()
        assert h.status == FailureInvestigation.OPEN and h.debug_turn_id == nxt.pk


@override_settings(CANOPY_AUTO_DEBUG_MAX_PER_HOUR=100, CANOPY_AUTO_DEBUG_MAX_PER_DAY=2)
def test_the_daily_cap(ada, ws, runner):
    ace = _agent(ws, "ace")
    for kind in ("alpha", "beta", "gamma"):
        _fail(ace, runner, f"failure {kind}")
    assert _debug_turns().count() == 2
    assert FailureInvestigation.objects.filter(status=FailureInvestigation.HELD).count() == 1


@override_settings(CANOPY_AUTO_DEBUG_MAX_PER_HOUR=2, CANOPY_AUTO_DEBUG_MAX_PER_DAY=10)
def test_turns_another_workspace_keys_like_debug_turns_do_not_spend_the_cap(ada, ws, runner):
    # Keys are unique per workspace and whoever posts a turn picks its key, so
    # `auto-debug:` is a guessable prefix, not the mark of a debug turn. A member
    # of an unrelated workspace posting turns under it must not exhaust the
    # debugger's cap and so silence the fleet's failure handling.
    other = a_workspace("elsewhere")
    mallory = a_member(other)
    bot = _agent(other, "mallory-bot")
    for i in range(5):
        services.enqueue_turn(
            agent=bot, origin=Turn.ORIGIN_API, idempotency_key=f"{auto_debug.KEY_PREFIX}{i}:1",
            prompt="hi", origin_ref={"auto_debug": i},
            initiator=who.for_user(mallory, via="api", assurance=who.PAT),
        )
    assert auto_debug.cap_blocks(timezone.now(), ws.slug) == ""

    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    assert inv.status == FailureInvestigation.OPEN and inv.debug_turn is not None


@override_settings(CANOPY_AUTO_DEBUG_MAX_PER_HOUR=1)
def test_a_held_investigation_retries_on_its_own_recurrence_once_the_cap_allows(ada, ws, runner):
    ace = _agent(ws, "ace")
    _fail(ace, runner, "first kind")
    _fail(ace, runner, "second kind")
    held = FailureInvestigation.objects.get(status=FailureInvestigation.HELD)
    _debug_turns().update(created_at=timezone.now() - dt.timedelta(hours=2))
    _fail(ace, runner, "second kind")
    held.refresh_from_db()
    assert held.status == FailureInvestigation.OPEN and held.debug_turn_id is not None


# ---- lost turns (opt-in) -----------------------------------------------------------------


def _expired(agent, runner):
    return Turn.objects.create(
        agent=agent, origin="slack", idempotency_key=f"lost-{uuid.uuid4()}", status=Turn.RUNNING,
        claimed_by=runner, lease_expires_at=timezone.now() - dt.timedelta(minutes=5),
    )


def test_a_lost_turn_does_not_trigger_by_default(ada, ws, runner):
    _expired(_agent(ws, "ace"), runner)
    claim.sweep_expired_leases()
    assert not FailureInvestigation.objects.exists()


def test_a_lost_turn_triggers_when_opted_in(ada, ws, runner):
    _expired(_agent(ws, "ace"), runner)
    with override_settings(CANOPY_AUTO_DEBUG_LOST=True):
        claim.sweep_expired_leases()
    inv = FailureInvestigation.objects.get()
    assert "lease expired" in inv.sample_note and _debug_turns().count() == 1


# ---- the API -------------------------------------------------------------------------------


def test_the_debugger_lists_and_resolves_through_the_api(ada, ws, runner):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    ada_login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=ada_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=ada.pk).update(user=ada_login)
    c = _client(ada_login)

    listed = c.get("/api/harness/failure-investigations/?status=open").json()
    assert [i["id"] for i in listed["items"]] == [inv.pk]
    assert c.get(f"/api/harness/failure-investigations/{inv.pk}").json()["occurrences"] == 1

    r = c.post(f"/api/harness/failure-investigations/{inv.pk}/resolve",
               data={"note": "fixed the delivery check", "still_broken": ""}, content_type="application/json")
    assert r.status_code == 200, r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED and inv.resolution_note == "fixed the delivery check"
    assert inv.resolved_by_id == ada_login.pk


def test_one_call_resolves_every_investigation_of_one_cause(ada, ws, runner):
    first, second, third = (FailureInvestigation.objects.create(
        fingerprint=f"f{n}", workspace=ws, normalized_note=f"n{n}", first_seen=timezone.now(),
        last_seen=timezone.now()) for n in range(3))
    ada_login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=ada_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=ada.pk).update(user=ada_login)
    c, url = _client(ada_login), f"/api/harness/failure-investigations/{first.pk}/resolve"
    said = {"note": "one bad query", "pr": "https://github.com/x/y/pull/1", "merged": True, "still_broken": ""}

    # One that is not there: nothing is resolved, not even the ones that are.
    r = c.post(url, data={**said, "also": [second.pk, 999_999]}, content_type="application/json")
    assert r.status_code == 404 and "999999" in r.json()["detail"], r.content
    assert not FailureInvestigation.objects.filter(status=FailureInvestigation.RESOLVED).exists()

    r = c.post(url, data={**said, "also": [second.pk, second.pk, first.pk]}, content_type="application/json")
    assert (r.status_code, r.json()["id"]) == (200, first.pk), r.content
    for inv in (first, second, third):
        inv.refresh_from_db()
    assert [(i.status, i.resolution_note, i.fix_pr) for i in (first, second)] == [
        (FailureInvestigation.RESOLVED, said["note"], said["pr"])] * 2
    assert third.status != FailureInvestigation.RESOLVED


@pytest.fixture
def debugger(ada, ws):
    login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=login, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.get_or_create(workspace=ws, user=ada.owner, defaults={"role": WorkspaceMembership.OWNER})
    Agent.objects.filter(pk=ada.pk).update(user=login)
    return _client(login)


def _resolve(client, inv, **said):
    return client.post(f"/api/harness/failure-investigations/{inv.pk}/resolve", data={"note": "Fixed the cause.", **said},
                       content_type="application/json")


LOST = "Two of the morning reports were never sent. Send them again from the reports page."


def test_what_a_fix_leaves_broken_goes_to_a_person_and_the_failure_is_still_resolved(
        ada, ws, runner, debugger, django_capture_on_commit_callbacks):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    with django_capture_on_commit_callbacks(execute=True):
        r = _resolve(debugger, inv, still_broken=LOST)
    assert r.status_code == 200, r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.RESOLVED and LOST in inv.resolution_note
    assert _alert(inv).status == Alert.RESOLVED
    left = Alert.objects.get(kind="left_over")
    assert (left.status, left.handler_user, left.body) == (Alert.OPEN, ada.owner, LOST)
    [sent] = [m for m in mail.outbox if m.to == [ada.owner.email]]
    assert LOST in sent.body
    alerts.tick(timezone.now() + dt.timedelta(days=9))          # it does not go away by itself
    left.refresh_from_db()
    assert left.status == Alert.OPEN
    assert [a.id for a in alerts.visible_actions(left, ada.owner)] == ["open", "done"]
    alerts.act(left, ada.owner, "done")
    assert left.status == Alert.RESOLVED


def test_an_agent_says_whether_anything_is_still_broken(ada, ws, runner, debugger):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    r = _resolve(debugger, inv)
    assert r.status_code == 409 and "still_broken" in r.json()["detail"]
    r = _resolve(debugger, inv, still_broken="The turn on that runner was lost.")
    assert r.status_code == 409 and "everyday" not in r.json()["detail"] and "runner" in r.json()["detail"]
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN and not Alert.objects.filter(kind="left_over").exists()
    assert "`still_broken`" in _debug_turns().get().prompt
    assert _resolve(_client(ada.owner), inv).status_code == 200      # a person is not asked


def test_what_is_left_goes_only_to_someone_who_handles_failures_there(ada, ws, runner, debugger):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    outsider = a_user("outsider@dimagi.com")
    for to in (outsider.email, "nobody@dimagi.com"):
        assert _resolve(debugger, inv, still_broken=LOST, still_broken_with=to).status_code == 409
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN and not Alert.objects.filter(kind="left_over").exists()


@pytest.mark.parametrize("merged", [None, False])
def test_an_agent_cannot_call_an_unmerged_fix_a_fix(ada, ws, runner, debugger, merged):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    r = _resolve(debugger, inv, still_broken="", pr="https://github.com/x/y/pull/1", merged=merged)
    assert r.status_code == 409 and "merge it" in r.json()["detail"]
    assert _resolve(debugger, inv, still_broken="", pr="https://github.com/x/y/pull/1", merged=True).status_code == 200


LIVE, MERGE = "a" * 40, "b" * 40
OWN_PR = "https://github.com/dimagi-internal/canopy-web/pull/12"


@pytest.fixture
def github(monkeypatch, settings):
    """GitHub's answers about canopy-web's own pull request 12: `said["compare"]` is how what is live stands to it."""
    from django.core.cache import cache

    from apps.common import github_public

    settings.CANOPY_RELEASE = LIVE
    cache.clear()
    said = {"pull": {"merged": True, "merge_commit_sha": MERGE}, "compare": "ahead", "asked": []}

    class Answer:
        def __init__(self, body):
            self.status_code, self.body, self.headers = (200 if body is not None else 503), body, {}

        def json(self):
            return self.body

    def get(path, params):
        said["asked"].append(path)
        if path == "/repos/dimagi-internal/canopy-web/pulls/12":
            return Answer(said["pull"])
        assert path == f"/repos/dimagi-internal/canopy-web/compare/{MERGE}...{LIVE}"
        return Answer(said["compare"] and {"status": said["compare"]})

    monkeypatch.setattr(github_public, "_raw_get", get)
    yield said
    cache.clear()


@pytest.mark.parametrize("pr", [OWN_PR, "dimagi-internal/canopy-web#12", "canopy-web#12"])
@pytest.mark.parametrize("compare", ["behind", "diverged"])
def test_an_agent_cannot_call_canopys_own_fix_done_before_it_is_live(ada, ws, runner, debugger, github, compare, pr):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    github["compare"] = compare
    r = _resolve(debugger, inv, still_broken=LOST, pr=pr, merged=True)
    assert r.status_code == 409 and "gh workflow run" in r.json()["detail"], r.content
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.OPEN and not Alert.objects.filter(kind="left_over").exists()
    assert _resolve(_client(ada.owner), inv, pr=pr, merged=True).status_code == 200      # a person is not asked


@pytest.mark.parametrize("compare", ["ahead", "identical", None])
def test_a_live_fix_resolves_and_so_does_one_github_does_not_answer_about(ada, ws, runner, debugger, github, compare):
    _fail(_agent(ws, "ace"), runner, "boom")
    github["compare"] = compare
    r = _resolve(debugger, FailureInvestigation.objects.get(), still_broken="", pr=OWN_PR, merged=True)
    assert r.status_code == 200 and len(github["asked"]) == 2, r.content


def test_only_canopys_own_pull_request_is_looked_up(ada, ws, runner, debugger, github, settings):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    for pr in ("https://github.com/dimagi-internal/canopy/pull/12", "https://github.com/x/canopy-web/pull/12", "#12", ""):
        assert _resolve(debugger, inv, still_broken="", pr=pr, merged=True).status_code == 200
    settings.CANOPY_RELEASE = ""                                        # a local build knows no release
    assert _resolve(debugger, inv, still_broken="", pr=OWN_PR, merged=True).status_code == 200
    assert github["asked"] == []


def test_a_runner_fix_waiting_for_its_deploy_is_kept_open_not_refused(ada, ws, runner, debugger, github):
    """`fix_commit` already has a way to wait: the investigation is pending deploy and closes once the fix is live."""
    fixed_at = timezone.now()
    _code(runner, "1111111aaaa", fixed_at - dt.timedelta(days=2))
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    github["compare"] = "behind"
    r = _resolve(debugger, inv, still_broken="", pr=OWN_PR, merged=True, fix_commit=FIX,
                 fix_committed_at=fixed_at.isoformat())
    assert r.status_code == 200 and r.json()["status"] == FailureInvestigation.PENDING_DEPLOY, r.content


def test_an_ordinary_editor_cannot_see_investigations(ada, ws, runner):
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    editor = a_user("editor@dimagi.com")
    WorkspaceMembership.objects.create(workspace=ws, user=editor, role=WorkspaceMembership.EDITOR)
    c = _client(editor)
    assert c.get("/api/harness/failure-investigations/").json()["items"] == []
    assert c.get(f"/api/harness/failure-investigations/{inv.pk}").status_code == 404
    assert c.post(f"/api/harness/failure-investigations/{inv.pk}/resolve",
                  data={"note": "x"}, content_type="application/json").status_code == 404


def test_a_turn_that_must_stay_on_sensitive_runners_is_never_re_processed(ada, ws, runner):
    # Its note can quote what the turn read, and the debugger runs wherever ada does
    from apps.canopy_sessions.models import Session

    ace = _agent(ws, "ace")
    s = Session.objects.create(agent=ace, workspace=ws, title="chat",
                               metadata={"runner_requirements": ["sensitive_data"]})
    n = next(_seq)
    turn = Turn.objects.create(
        origin="canopy_web_chat", idempotency_key=f"t-{n}-{uuid.uuid4()}",
        status=Turn.RUNNING, claimed_by=runner, claimed_at=timezone.now(),
        session_key=f"c-ace-{n}", chat_session=s,
    )
    services.finish_turn(turn, status=Turn.FAILED, result_note=NOT_RECEIVED.format(task="x"))

    assert not FailureInvestigation.objects.exists()
    assert not _debug_turns().exists()


def test_the_prompt_carries_the_delivery_evidence_but_not_the_words(ada, ws, runner):
    """Investigation 2: the debugger got 404 on the failed chat turns (the chat ACL),
    so it could not see which recovery path the runner took. canopy copies the
    diagnostic fields into the prompt; what the composer and screen showed stays
    behind the ACL."""
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="slack", idempotency_key="evidence",
                               status=Turn.RUNNING, claimed_by=runner, session_key="s-9")
    for seq, payload in enumerate([
        {"status": "delivery_snapshot", "task": "s-9", "found": True, "running": False,
         "line": "my private words"},
        {"status": "delivery_retry", "task": "s-9", "attempt": 1, "action": "leave",
         "reason": "composer_not_visible"},
        {"status": "delivery_screen", "task": "s-9", "attempt": 1,
         "screen_tail": "a secret on screen"},
        {"status": "undelivered", "task": "s-9", "reason": "composer_not_visible", "landed": "no"},
        {"status": "reused_session", "task": "s-9"},
    ], start=1):
        TurnEvent.objects.create(turn=turn, seq=seq, kind="status", payload=payload)
    prompt = auto_debug.render_prompt(
        FailureInvestigation(pk=7, occurrences=1, first_seen=timezone.now(),
                             last_seen=timezone.now()), turn)
    assert "status=delivery_snapshot found=True running=False" in prompt
    assert "reason=composer_not_visible" in prompt
    assert "withheld here: line" in prompt and "withheld here: screen_tail" in prompt
    assert "my private words" not in prompt and "a secret on screen" not in prompt
    assert "reused_session" not in prompt
    # The runner's own verdict, so the debugger never needs the transcript.
    assert "landed: no" in prompt and auto_debug.landed(turn) == "no"


def test_the_prompt_carries_the_transcript_evidence_on_an_undelivered_event(ada, ws, runner):
    """`landed=no` holds only if the runner watched the file the session was writing;
    the undelivered event says whether that file grew and is still the current one."""
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="email", idempotency_key="transcript-ev",
                               status=Turn.RUNNING, claimed_by=runner, session_key="s-12")
    TurnEvent.objects.create(turn=turn, seq=1, kind="status", payload={
        "status": "undelivered", "task": "s-12", "reason": "session_busy_timeout",
        "landed": "no", "transcript_grew_bytes": 0, "transcript_still_current": False})
    prompt = auto_debug.render_prompt(
        FailureInvestigation(pk=10, occurrences=1, first_seen=timezone.now(),
                             last_seen=timezone.now()), turn)
    assert "transcript_grew_bytes=0 transcript_still_current=False" in prompt


def test_the_prompt_lists_the_sessions_earlier_turns_as_metadata(ada, ws, runner):
    """A message typed into a busy session: the earlier turn on the same session that
    the session was still working on, and a re-created session, are in the prompt,
    without any agent's reply."""
    ace = _agent(ws, "ace")
    chat = Session.objects.create(agent=ace, workspace=ws, title="Vaccine Delivery Demo")
    base = timezone.now() - dt.timedelta(hours=1)
    for i, note in enumerate(["created session 'c-demo-09b0'",
                              "I replied to everyone on the thread with the private plan",
                              "created session 'c-demo-09b0'"]):
        Turn.objects.create(origin="email", idempotency_key=f"tl-{i}",
                            status=Turn.DONE, chat_session=chat, result_note=note,
                            created_at=base + dt.timedelta(minutes=i))
    turn = Turn.objects.create(origin="email", idempotency_key="tl-failed",
                               status=Turn.RUNNING, claimed_by=runner, chat_session=chat,
                               session_key="c-demo-09b0")
    prompt = auto_debug.render_prompt(
        FailureInvestigation(pk=11, occurrences=1, first_seen=timezone.now(),
                             last_seen=timezone.now()), turn)
    assert "Earlier turns on the same session" in prompt
    assert prompt.count("note: created session 'c-demo-09b0'") == 2
    assert "note: (note withheld)" in prompt
    assert "private plan" not in prompt
    assert f"get_session_info` on {chat.pk}" in prompt


def test_the_prompt_carries_a_failed_reuse_sends_cdp_error(ada, ws, runner):
    """"reuse failed on existing session … not spawning a duplicate" names no error;
    the runner records which one only on its `kind="error"` reuse_send_failed
    event, which the prompt carries."""
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="email", idempotency_key="reuse-err",
                               status=Turn.RUNNING, claimed_by=runner, session_key="s-10")
    TurnEvent.objects.create(turn=turn, seq=1, kind="error", payload={
        "status": "reuse_send_failed", "task": "s-10", "task_state": "live",
        "detail": "COMPOSER_NOT_VISIBLE: no input line in the rendered frame"})
    TurnEvent.objects.create(turn=turn, seq=2, kind="error", payload={
        "status": "runner_crashed", "detail": "unrelated"})
    prompt = auto_debug.render_prompt(
        FailureInvestigation(pk=8, occurrences=1, first_seen=timezone.now(),
                             last_seen=timezone.now()), turn)
    assert "status=reuse_send_failed detail=COMPOSER_NOT_VISIBLE" in prompt
    assert "runner_crashed" not in prompt


def test_the_prompt_carries_the_runners_lifecycle_events_but_not_paths_or_stderr(ada, ws, runner):
    """Two turns that end "cancelled (the adapter's own)" a second apart: whether a
    new daemon had ADOPTED them across a handoff is on their ledgers, behind the
    chat ACL, so the prompt carries the lifecycle events."""
    ace = _agent(ws, "ace")
    turn = Turn.objects.create(agent=ace, origin="canopy_web_chat", idempotency_key="lifecycle",
                               status=Turn.RUNNING, claimed_by=runner, session_key="s-11")
    for seq, payload in enumerate([
        {"event": "started", "pid": 41, "agent": "ace", "executor": "acp",
         "cwd": "/home/x/private-path"},
        {"event": "adopted", "pid": 41, "executor": "acp", "attempt": "a1", "exited": False},
        {"event": "exited", "ok": False, "executor": "acp", "stop_reason": "cancelled",
         "detail": "adapter stderr quoting a person"},
    ], start=1):
        TurnEvent.objects.create(turn=turn, seq=seq, kind="lifecycle", payload=payload)
    prompt = auto_debug.render_prompt(
        FailureInvestigation(pk=9, occurrences=1, first_seen=timezone.now(),
                             last_seen=timezone.now()), turn)
    assert "event=adopted executor=acp pid=41 attempt=a1 exited=False" in prompt
    assert "event=exited executor=acp ok=False stop_reason=cancelled" in prompt
    assert "private-path" not in prompt and "quoting a person" not in prompt


# ---- what the people who debug a failure may see of its turns ---------------------


def test_the_debugger_sees_a_private_chats_failed_turn_as_metadata_not_content(
        ada, ws, runner, django_capture_on_commit_callbacks):
    """A failed turn in someone's own chat is behind the chat ACL: its own routes 404
    for the debugger (and for the agent's own login). The investigation still says
    what kind of turn failed, on which agent and runner, and never what was said."""
    ada_login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=ada_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=ada.pk).update(user=ada_login)
    budgy = _agent(ws, "budgy")
    asker = a_member()
    chat = Session.objects.create(workspace=ws, agent=budgy, created_by=asker,
                                  origin=Session.ORIGIN_WEB)
    turn = Turn.objects.create(
        chat_session=chat, workspace=ws, origin="canopy_web_chat",
        idempotency_key=f"chat-{uuid.uuid4()}", prompt="SECRET budget question",
        status=Turn.RUNNING, claimed_by=runner, claimed_at=timezone.now(),
        session_key="c-budgy-chat-1", initiator_kind="user", initiator_via="canopy_web_chat",
        initiator_user=asker, capability="confined", turn_mode="manual")
    with django_capture_on_commit_callbacks(execute=True):
        services.finish_turn(turn, status=Turn.FAILED, result_note="sf boom")
    inv = FailureInvestigation.objects.get()
    c = _client(ada_login)

    assert c.get(f"/api/harness/turns/{turn.pk}").status_code == 404   # the chat stays its people's

    r = c.get(f"/api/harness/failure-investigations/{inv.pk}")
    assert r.status_code == 200, r.content
    [row] = r.json()["failed_turns"]
    assert row["id"] == str(turn.pk) and row["agent"] == "budgy"
    assert row["chat"] is True and row["private_chat"] is True
    assert (row["initiator_kind"], row["profile"], row["turn_mode"]) == ("user", "confined", "manual")
    assert row["runner"] == runner.name and row["status"] == Turn.FAILED
    body = r.content.decode()
    assert "SECRET" not in body and asker.email not in body


def test_an_agent_turn_reads_as_not_a_chat_and_a_vanished_turn_as_just_its_id(
        ada, ws, runner, django_capture_on_commit_callbacks):
    ada_login = a_user("ada@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=ws, user=ada_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=ada.pk).update(user=ada_login)
    with django_capture_on_commit_callbacks(execute=True):
        _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    FailureInvestigation.objects.filter(pk=inv.pk).update(turn_ids=[*inv.turn_ids, str(uuid.uuid4())])
    rows = _client(ada_login).get(f"/api/harness/failure-investigations/{inv.pk}").json()["failed_turns"]
    assert rows[0]["agent"] == "ace" and rows[0]["chat"] is False and rows[0]["private_chat"] is False
    assert set(rows[1]) >= {"id"} and rows[1]["agent"] == ""


@pytest.mark.parametrize("ask", [
    'Send Ada this in a canopy chat: "make them again for me".',
    "Tell your agent to go ahead.", "Reply to me with a yes."])
def test_an_agent_may_not_have_a_person_carry_its_message(ada, ws, runner, ask):
    """All it needs is a yes, and a yes is a button (an approval request)."""
    login = a_user("ada@dimagi-ai.com")
    Agent.objects.filter(pk=ada.pk).update(user=login)
    _fail(_agent(ws, "ace"), runner, "boom")
    inv = FailureInvestigation.objects.get()
    assert "file_approval" in _debug_turns().get().prompt
    with pytest.raises(ValueError, match="file_approval"):
        auto_debug.hand_off(inv, ask=ask, by=login)
    auto_debug.hand_off(inv, ask="Sign Claude back in, then open Ada in Canopy.", by=login)
    assert inv.status == FailureInvestigation.ESCALATED
