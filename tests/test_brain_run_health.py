"""Run health: how a learning run went at reading what it was served (`health`), told on its target's scorecard and
the runs list, reported by the run itself (`brain_report`) when something stopped it, looked into by an agent at once
(`health.investigate`), and raised to its accountable person only when the next run has trouble too (`alerts_run_health`)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from canopy_cron import next_slots
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.attention import alerts
from apps.attention.models import Alert
from apps.brain import alerts_run_health, health, reading, runs, sources, targets
from apps.brain.models import BrainRun, BrainSource, BrainTarget, LearningConsent, SourceLink
from apps.canopy_sessions.models import Message, Session
from apps.common import github_public
from apps.harness import auto_debug, schedule_turns
from apps.harness import services as harness
from apps.harness.models import AgentSchedule, FailureInvestigation, Turn
from tests.fixtures.brain_world import aim, brain_world, member, user
from tests.fixtures.brain_world import start_target as _start
from tests.fixtures.built_once import built_once
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db


def _chat(ws, who, title):
    s = Session.objects.create(workspace=ws, created_by=who, origin=Session.ORIGIN_WEB, title=title)
    Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=f"{title} said this",
                           author={"user_id": who.pk})
    sources.for_session(s)
    return s


@built_once
def w():
    out = brain_world()
    out.pop("session").delete()
    ws, owner = out["ws"], out["owner"]
    out["op"] = looks_into_failures(Agent.objects.create(slug="ada", name="Ada", owner=owner, workspace=ws, user=user("ada_login")))
    member(out["op"].user, ws)
    sys = out["sys"]
    sys.purposes, sys.output_kinds, sys.entry, sys.registered_by, sys.subject_type = (
        ["improve"], ["finding"], "/canopy:brain-learn", owner, "system")
    sys.save()
    sys.operators.set([out["op"]])
    for u in (out["alice"], out["bob"]):
        LearningConsent.objects.create(user=u, classes=["system"])
    out["target"] = aim(sys, ws, by=owner)
    _chat(ws, out["alice"], "one")
    _chat(ws, out["bob"], "two")
    return out


def _raised():
    alerts.apply_reconcile(alerts_run_health.KIND, alerts_run_health.reconcile(timezone.now()), timezone.now())
    return list(Alert.objects.filter(kind=alerts_run_health.KIND, status=Alert.OPEN))


def _blind(w):
    """A run served its sessions, whose answer is lost on the way, ending as its turn ends."""
    run = _start(w)
    assert len(reading.read_next(run, limit=5)["sources"]) == 2
    turn = Turn.objects.get(chat_session_id=run.session_id)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, started_at=timezone.now())
    turn.refresh_from_db()
    harness.finish_turn(turn, status=Turn.DONE, result_note="could not read")
    return run


def test_a_run_whose_pages_never_arrived_is_blind_and_an_agent_has_it_not_a_person(w):
    _blind(w)
    row = health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]
    assert (row["health"], row["served"], row["unreceived"]) == (health.BLIND, 2, 2)
    [alert] = _raised()
    assert (alert.handler_agent_id, alert.handler_user_id) == (w["op"].pk, None)
    assert "read none of the 2 sessions" in alert.details and "Nothing is needed" in alert.body


def test_a_blind_run_starts_one_debug_turn_and_a_repeat_only_counts(w):
    run = _blind(w)
    [inv] = FailureInvestigation.objects.all()
    [debug] = auto_debug.debug_turns()
    assert f"Learning run {run.pk}" in debug.prompt and "did not do its job" in debug.prompt
    assert f"target_id={w['target'].pk}" in debug.prompt
    _blind(w)
    inv.refresh_from_db()
    assert inv.occurrences == 2 and auto_debug.debug_turns().count() == 1


def test_a_clean_run_is_not_looked_into(w):
    run = _start(w)
    page = reading.read_next(run, limit=5)
    reading.read_next(run, after=page["next_after"], limit=5)
    turn = Turn.objects.get(chat_session_id=run.session_id)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, started_at=timezone.now())
    turn.refresh_from_db()
    harness.finish_turn(turn, status=Turn.DONE, result_note="read them")
    assert not FailureInvestigation.objects.exists()


def _debugger_ends():
    [debug] = auto_debug.debug_turns()
    Turn.objects.filter(pk=debug.pk).update(status=Turn.RUNNING, started_at=timezone.now())
    debug.refresh_from_db()
    harness.finish_turn(debug, status=Turn.DONE, result_note="stopped")


def _handler():
    [alert] = _raised()
    return alert.handler_user_id


def test_two_bad_runs_in_a_row_stay_with_the_agent_while_it_looks(w):
    _blind(w)
    _raised()
    _blind(w)
    [alert] = _raised()
    assert (alert.handler_agent_id, alert.handler_user_id) == (w["op"].pk, None)
    assert "Nothing is needed" in alert.body


@pytest.mark.parametrize("status", [FailureInvestigation.OPEN, FailureInvestigation.HELD,
                                    FailureInvestigation.DEBUGGER_FAILED])
def test_two_bad_runs_go_to_the_accountable_person_once_no_agent_has_it(w, status):
    _blind(w)
    _blind(w)
    _debugger_ends()
    FailureInvestigation.objects.update(status=status)
    [alert] = _raised()
    assert alert.handler_user_id == w["owner"].pk and "failed twice in a row" in alert.body


def test_a_fix_no_run_has_tried_yet_is_not_a_person_s(w):
    _blind(w)
    _blind(w)
    auto_debug.resolve(FailureInvestigation.objects.get(), note="fixed", by=w["op"].user)
    _debugger_ends()
    assert _handler() is None


def test_a_fix_with_nothing_left_to_read_ends_the_alert(w):
    _blind(w)
    LearningConsent.objects.update(revoked_at=timezone.now())           # nothing is due, so no next run will come
    assert _raised(), "nobody has fixed it"
    auto_debug.resolve(FailureInvestigation.objects.get(), note="fixed", by=w["op"].user)
    assert _raised() == []
    LearningConsent.objects.update(revoked_at=None)
    assert _raised(), "a next run is coming, and it is what shows whether the fix holds"


def test_a_fix_that_did_not_hold_is_a_person_s_even_while_the_agent_looks_again(w):
    _blind(w)
    auto_debug.resolve(FailureInvestigation.objects.get(), note="fixed", by=w["op"].user)
    _blind(w)
    assert _handler() == w["owner"].pk


def test_a_person_the_investigation_was_handed_to_is_not_told_twice(w):
    _blind(w)
    _blind(w)
    auto_debug.hand_off(FailureInvestigation.objects.get(), ask="the reading needs a decision", to=w["owner"])
    [alert] = _raised()
    assert alert.handler_user_id is None


def test_a_clean_run_is_ok_and_ends_the_alert(w):
    bad = _start(w)
    reading.read_next(bad, limit=5)
    runs.finish(bad, ok=True)
    assert _raised()
    good = _start(w)                                                   # the two are due again: they were not learned
    page = reading.read_next(good, limit=5)
    assert len(page["sources"]) == 2
    reading.read_next(good, after=page["next_after"], limit=5)
    runs.finish(good, ok=True)
    assert health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]["health"] == health.OK
    assert _raised() == []


def test_a_run_reports_what_stopped_it_scrubbed_and_it_shows_as_troubled(w):
    run = _start(w)
    page = reading.read_next(run, limit=5)
    reading.read_next(run, after=page["next_after"], limit=5)
    health.report(run, kind="tool", detail="the transcript rail blocked a file ghp_" + "a" * 36, sources=[1])
    runs.finish(run, ok=True)
    row = health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]
    assert row["health"] == health.TROUBLED and row["problems"][0]["kind"] == "tool"
    assert "ghp_" not in row["problems"][0]["detail"]
    assert _raised() == []      # it read what it was served: the note is on the scorecard, and nobody is alerted


def _read_with_notes(w, *kinds):
    """A run that reads all it is served and leaves these notes, ending as its turn ends."""
    run = _start(w)
    page = reading.read_next(run, limit=5)
    reading.read_next(run, after=page["next_after"], limit=5)
    for k in kinds:
        kind, detail, sources, *fixed_by = (k, f"a {k} note", ()) if isinstance(k, str) else k
        health.report(run, kind=kind, detail=detail, sources=sources, fixed_by="".join(fixed_by))
    turn = Turn.objects.get(chat_session_id=run.session_id)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, started_at=timezone.now())
    turn.refresh_from_db()
    harness.finish_turn(turn, status=Turn.DONE, result_note="read them")
    return run


def test_a_run_that_read_after_a_blind_one_ends_the_alert_whatever_notes_it_left(w):
    _blind(w)
    assert len(_raised()) == 1
    _read_with_notes(w, "tool", "budget")
    assert _raised() == []


def test_a_read_problem_is_alerted_on_even_when_every_page_arrived(w):
    _read_with_notes(w, "read")
    [alert] = _raised()
    assert "reported a problem with its own reading" in alert.details and alert.handler_user_id is None


@pytest.mark.parametrize("kinds,looked", [(["budget"], False), (["tool", "budget"], True), (["other"], True)])
def test_an_agent_looks_at_a_note_about_a_tool_and_not_at_a_spent_budget(w, kinds, looked):
    _read_with_notes(w, *kinds)
    assert FailureInvestigation.objects.exists() is looked


#: One fault as three runs worded and filed it, and others that are not it.
REPEATED = ("other", "Two long sessions are served with the same rows repeated many times under new indexes, so most of "
            "the reading went to repeats", [121, 140])
REPEATED_AGAIN = ("read", "The stored transcript of source 121 holds the same thread many times over, so its new rows are "
                  "mostly repeats", ())
NEVER_SERVED = ("read", "Sessions listed as due at the start were never served: naming each gave 404 not due for this run",
                [150])
NO_ANSWER = ("tool", "get_output answered 404 for eight open findings named in the context", ())
SHOWN_KEY = ("other", "A login key in source 121 reached the page unmasked", ())


def _notes():
    return [inv.sample_note for inv in FailureInvestigation.objects.order_by("pk")]


def test_one_fault_is_one_investigation_however_each_run_words_and_files_it(w):
    for n, notes in enumerate([(REPEATED,), (REPEATED_AGAIN,), (NO_ANSWER, REPEATED)]):
        _chat(w["ws"], w["alice"], f"more {n}")
        _read_with_notes(w, *notes)
    repeated, no_answer = FailureInvestigation.objects.order_by("pk")
    assert repeated.occurrences == 3 and no_answer.occurrences == 1
    assert "get_output" in no_answer.sample_note and "get_output" not in repeated.sample_note


def test_a_runs_separate_faults_are_separate_investigations_and_one_debug_turn(w):
    run = _read_with_notes(w, REPEATED, NEVER_SERVED, NO_ANSWER, SHOWN_KEY, "budget")
    assert [any(said[1][:20] in n for n in _notes()) for said in (REPEATED, NEVER_SERVED, NO_ANSWER, SHOWN_KEY)] == [True] * 4
    assert FailureInvestigation.objects.count() == 4
    [debug] = auto_debug.debug_turns()
    assert {inv.debug_turn_id for inv in FailureInvestigation.objects.all()} == {debug.pk}
    assert all(said[1][:20] in debug.prompt for said in (REPEATED, NEVER_SERVED, NO_ANSWER, SHOWN_KEY))
    run.refresh_from_db()
    assert [bool(p.get("investigation")) for p in run.problems] == [True] * 4 + [False]


def test_a_new_fault_of_a_kind_already_looked_into_is_not_lost_in_it(w):
    _read_with_notes(w, REPEATED_AGAIN)
    _chat(w["ws"], w["alice"], "more")
    _read_with_notes(w, NEVER_SERVED)
    first, second = FailureInvestigation.objects.order_by("pk")
    assert "same thread" in first.sample_note and "never served" in second.sample_note


def test_a_fault_that_was_fixed_is_not_the_next_one_that_sounds_like_it(w):
    _read_with_notes(w, REPEATED)
    auto_debug.resolve(FailureInvestigation.objects.get(), note="fixed", by=w["op"].user)
    _chat(w["ws"], w["alice"], "more")
    _read_with_notes(w, REPEATED_AGAIN)
    assert [i.occurrences for i in FailureInvestigation.objects.order_by("pk")] == [1, 1]


def test_another_fault_being_looked_into_does_not_hide_that_a_run_could_not_read(w):
    for n in range(2):
        _chat(w["ws"], w["alice"], f"more {n}")
        _read_with_notes(w, NO_ANSWER, NEVER_SERVED)
    FailureInvestigation.objects.filter(sample_note__contains="never served").update(
        status=FailureInvestigation.DEBUGGER_FAILED)
    assert _handler() == w["owner"].pk


FIX = "https://github.com/acme/tools/pull/9"
EMPTY = "8 of the 50 sessions served held no messages. The cause is known"


def _github(monkeypatch, body="", state="open"):
    class Page:
        status_code, headers = 200, {}

        def json(self):
            return {"state": state, "body": body}
    cache.clear()
    monkeypatch.setattr(github_public, "_raw_get", lambda path, params: Page())


def _reports_known(w, title):
    _chat(w["ws"], w["alice"], title)
    run = _read_with_notes(w, ("read", EMPTY, (), FIX))
    run.refresh_from_db()
    return run


def test_a_report_of_a_fault_being_fixed_starts_no_debug_turn_and_counts_on_its_investigation(w, monkeypatch):
    _read_with_notes(w, NO_ANSWER)
    inv = FailureInvestigation.objects.get()
    _github(monkeypatch, body=f"The fix. Failure investigation {inv.pk} (30 Dec), failed turn x.")
    assert _reports_known(w, "more").problems[0]["investigation"] == inv.pk
    _github(monkeypatch, body="Edited: it names none now.")
    assert _reports_known(w, "again").problems[0]["investigation"] == inv.pk      # as the earlier report of that fix
    inv.refresh_from_db()
    assert (inv.occurrences, FailureInvestigation.objects.count(), len(auto_debug.debug_turns())) == (3, 1, 1)


@pytest.mark.parametrize("status", [FailureInvestigation.HELD, FailureInvestigation.PENDING_DEPLOY])
def test_a_fault_being_fixed_starts_nothing_and_changes_nothing_on_its_investigation(w, monkeypatch, status):
    _read_with_notes(w, NO_ANSWER)
    FailureInvestigation.objects.update(status=status)
    before = FailureInvestigation.objects.get()
    _github(monkeypatch, body=f"Investigation {before.pk}")
    _reports_known(w, "more")
    now = FailureInvestigation.objects.get()
    assert (now.status, now.sample_note, now.occurrences) == (status, before.sample_note, 2)
    assert len(auto_debug.debug_turns()) == 1


def test_a_later_report_that_no_fix_is_open_for_is_not_lost_in_where_the_fixed_one_counted(w, monkeypatch):
    _read_with_notes(w, NO_ANSWER)
    _github(monkeypatch, body=f"Unrelated to investigation {FailureInvestigation.objects.get().pk}")
    _reports_known(w, "more")
    _chat(w["ws"], w["alice"], "again")
    _read_with_notes(w, ("read", EMPTY, ()))
    assert [EMPTY in n for n in _notes()] == [False, True]


def test_a_fix_named_in_a_run_that_lost_sessions_does_not_count_on_the_lost_sessions(w, monkeypatch):
    _github(monkeypatch)
    run = _blind(w)
    BrainRun.objects.filter(pk=run.pk).update(problems=[{
        "kind": "read", "detail": EMPTY, "investigation": FailureInvestigation.objects.get().pk,
        "fix": {"url": FIX, "investigations": []}}])
    assert "investigation" not in _reports_known(w, "more").problems[0]


def test_a_fix_that_names_two_investigations_counts_on_neither(w, monkeypatch):
    _read_with_notes(w, NO_ANSWER, NEVER_SERVED)
    one, two = FailureInvestigation.objects.order_by("pk")
    _github(monkeypatch, body=f"Not investigation {one.pk}. Fixes investigation {two.pk}")
    assert "investigation" not in _reports_known(w, "more").problems[0]
    assert {i.occurrences for i in FailureInvestigation.objects.all()} == {1}


def test_a_fault_being_fixed_with_no_investigation_stays_on_the_run(w, monkeypatch):
    other = FailureInvestigation.objects.create(
        workspace=w["ws"], fingerprint="f", normalized_note="not a learning run's", first_seen=timezone.now(),
        last_seen=timezone.now())
    _github(monkeypatch, body=f"Investigation {other.pk}")
    run = _reports_known(w, "more")
    assert run.problems[0]["fix"]["url"] == FIX and "investigation" not in run.problems[0]
    assert FailureInvestigation.objects.get() == other and not auto_debug.debug_turns()


def test_two_runs_stopped_by_what_an_open_pull_request_fixes_are_no_person_s(w, monkeypatch):
    _github(monkeypatch)
    _reports_known(w, "more")
    _reports_known(w, "again")
    assert _handler() is None
    BrainRun.objects.update(problems=[{"kind": "read", "detail": EMPTY}])
    assert _handler() == w["owner"].pk


@pytest.mark.parametrize("state", ["closed", None])
def test_a_fault_whose_fix_is_not_open_or_cannot_be_read_is_looked_into(w, monkeypatch, state):
    if state:
        _github(monkeypatch, state=state)
    _reports_known(w, "more")
    [debug] = auto_debug.debug_turns()
    assert "held no messages" in debug.prompt
    assert "so the next run reads it again" not in debug.prompt               # every session arrived


def test_sessions_that_never_arrived_are_looked_into_whatever_fix_the_run_names(w, monkeypatch):
    _github(monkeypatch)
    real = health.report
    monkeypatch.setattr(reading, "read_next", lambda run, _read=reading.read_next, **kw: (
        _read(run, **kw), real(run, kind="read", detail=EMPTY, fixed_by=FIX))[0])
    _blind(w)
    [debug] = auto_debug.debug_turns()
    assert "so the next run reads it again" in debug.prompt


def test_a_fix_that_is_no_pull_request_is_refused(w):
    with pytest.raises(health.ReportRefusedError):
        health.report(_start(w), kind="read", detail="x", fixed_by="canopy-web #9")


def test_a_report_is_refused_after_the_run_or_of_an_unknown_kind(w):
    run = _start(w)
    with pytest.raises(health.ReportRefusedError):
        health.report(run, kind="mood", detail="x")
    runs.finish(run, ok=True)
    with pytest.raises(health.ReportRefusedError):
        health.report(BrainRun.objects.get(pk=run.pk), kind="read", detail="late")


def test_the_scorecard_lists_a_target_s_runs_with_their_health(w):
    run = _start(w)
    reading.read_next(run, limit=5)
    runs.finish(run, ok=True)
    c = Client()
    c.force_login(w["owner"])
    got = c.get(f"/api/w/{w['ws'].pk}/brain/scorecard").json()
    [t] = [x for x in got["targets"] if x["target"] == w["target"].pk]
    assert t["runs"][0]["health"] == "blind" and t["health"]["blind"] == 1


def test_the_line_a_debugger_gets_puts_the_budget_note_last():
    row = {"problems": [{"kind": k, "detail": k * 3} for k in ("budget", "tool", "read")]}
    assert health.said(row) == "read: readreadread; tool: tooltooltool; budget: budgetbudgetbudget"


def _aimed_ago(w, **ago):
    BrainTarget.objects.filter(pk=w["target"].pk).update(created_at=timezone.now() - timedelta(**ago))
    AgentSchedule.objects.filter(pk=w["target"].schedule_id).update(created_at=timezone.now() - timedelta(**ago))


def test_a_target_that_never_ran_is_told_to_its_operator_agent_with_why(w):
    _aimed_ago(w, minutes=1)
    assert _raised() == []                                  # its first slot is not a day past
    _aimed_ago(w, days=16)
    (a,) = _raised()
    assert a.title.endswith("has never run") and a.handler_agent == w["op"] and a.handler_user is None
    assert "none was started" in a.details and a.work_started_at is None

    w["sys"].enabled = False
    w["sys"].save()
    (a,) = _raised()
    assert "Why no run starts: " in a.details and "none was started" not in a.details

    w["sys"].enabled = True
    w["sys"].save()
    _start(w)
    assert _raised() == []


def _fired(w, slot, *, sessions_due):
    """The target's schedule fired at `slot`, with or without something to read then."""
    if not sessions_due:
        held = list(LearningConsent.objects.values_list("pk", flat=True))
        LearningConsent.objects.filter(pk__in=held).update(revoked_at=timezone.now())
    with pytest.MonkeyPatch.context() as mp:
        if sessions_due:            # the slot was used and the start was lost
            mp.setattr(targets, "start", lambda *a, **k: (None, "the start was lost"))
        schedule_turns.fire_schedule(AgentSchedule.objects.get(pk=w["target"].schedule_id), slot)
    if not sessions_due:
        LearningConsent.objects.filter(pk__in=held).update(revoked_at=None)
    assert not BrainRun.objects.filter(target=w["target"]).exists()


def _latest_slot(w, back=0):
    s = AgentSchedule.objects.get(pk=w["target"].schedule_id)
    slots = next_slots(s.cron, s.timezone, now=timezone.now() - timedelta(days=5), count=9)
    return [x for x in slots if x <= timezone.now()][-1 - back]


def test_sessions_that_came_after_the_latest_slot_wait_for_the_next_one_with_no_alert(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w), sessions_due=False)
    assert targets.has_new(w["target"]) and _raised() == []


def test_sessions_that_were_due_at_the_latest_slot_with_no_run_are_told(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w), sessions_due=True)
    (a,) = _raised()
    assert "none was started" in a.details and a.work_started_at is None


def test_a_slot_that_passed_unfired_since_the_empty_one_is_told(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w, back=2), sessions_due=False)
    (a,) = _raised()
    assert "none was started" in a.details


def test_a_target_with_nothing_to_read_is_shown_and_owes_no_work(w):
    LearningConsent.objects.all().delete()
    _aimed_ago(w, days=16)
    (a,) = _raised()
    assert "there is nothing it may read" in a.details and a.work_started_at is not None


def test_a_link_judge_is_told_of_only_while_it_has_ties_to_sort(w):
    project = AgentProject.objects.create(workspace=w["ws"], name="Garden", handle="garden",
                                          status=AgentProject.ACTIVE)
    judge = w["sys"]
    judge.purposes, judge.purpose_class, judge.subject_type = [reading.JUDGE], "project", "project"
    judge.save()
    BrainTarget.objects.filter(pk=w["target"].pk).update(project=project)
    _aimed_ago(w, days=16)
    assert _raised() == [], "with every tie settled, it has done its work"
    source = BrainSource.objects.filter(session__workspace=w["ws"]).first()
    SourceLink.objects.create(source=source, subject=str(project.pk), how=SourceLink.SIGNALS, tier=SourceLink.CANDIDATE)
    (a,) = _raised()                                         # nobody agreed to project learning, so it may not read it
    assert "there is nothing it may read" in a.details


def test_a_target_switched_off_is_left_alone(w):
    _aimed_ago(w, days=16)
    AgentSchedule.objects.filter(pk=w["target"].schedule_id).update(enabled=False)
    assert _raised() == []


def _patch_schedule(w, **fields):
    from apps.harness import schedule_services
    s = AgentSchedule.objects.get(pk=w["target"].schedule_id)
    schedule_services.update_schedule(w["owner"], s.agent.slug, s.pk, fields, workspace_slug=s.agent.workspace_id)


@pytest.mark.parametrize("change", ["paused", "resumed", "retimed", "off_and_on", "run_now", "old_slot", "another_zone"])
def test_an_empty_slot_still_counts_after_the_schedule_is_touched(w, change):
    _aimed_ago(w, days=16)
    slot = _latest_slot(w)
    if change == "another_zone":
        from zoneinfo import ZoneInfo
        slot = slot.astimezone(ZoneInfo("Asia/Kolkata"))
    _fired(w, slot, sessions_due=False)
    s = AgentSchedule.objects.get(pk=w["target"].schedule_id)
    if change in ("paused", "resumed"):
        _patch_schedule(w, paused_until=timezone.now() + timedelta(days=3))
    if change == "resumed":
        _patch_schedule(w, paused_until=None)
    if change == "retimed":
        _patch_schedule(w, cron=f"{(timezone.now() - timedelta(hours=2)).minute} {(timezone.now() - timedelta(hours=2)).hour} * * *")
    if change == "off_and_on":
        _patch_schedule(w, enabled=False)
        _patch_schedule(w, enabled=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(targets, "start", lambda *a, **k: (None, "it was refused"))
        if change == "run_now":
            targets.announce(s, None, manual=True)
        if change == "old_slot":
            targets.announce(s, _latest_slot(w, back=1))
    assert targets.has_new(w["target"]) and _raised() == []


def test_a_lost_start_is_still_told_after_an_empty_run_now(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w), sessions_due=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(targets, "start", lambda *a, **k: (None, targets.NOTHING_NEW))
        targets.announce(AgentSchedule.objects.get(pk=w["target"].schedule_id), None, manual=True)
    assert len(_raised()) == 1


def test_an_empty_slot_that_was_also_refused_is_still_an_empty_slot(w):
    _aimed_ago(w, days=16)
    w["sys"].enabled = False
    w["sys"].save()
    _fired(w, _latest_slot(w), sessions_due=False)
    w["sys"].enabled = True
    w["sys"].save()
    assert targets.has_new(w["target"]) and _raised() == []


def test_a_slot_refused_with_sessions_due_is_told_until_the_refusal_is_gone(w):
    _aimed_ago(w, days=16)
    w["sys"].enabled = False
    w["sys"].save()
    schedule_turns.fire_schedule(AgentSchedule.objects.get(pk=w["target"].schedule_id), _latest_slot(w))
    (a,) = _raised()
    assert "Why no run starts: " in a.details
    w["sys"].enabled = True
    w["sys"].save()
    assert _raised() == []                                  # the next slot reads them


def test_a_start_that_broke_after_an_empty_slot_is_told(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w, back=1), sessions_due=False)

    def broken(*_a, **_k):
        raise RuntimeError("no")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(targets, "start", broken)
        with pytest.raises(RuntimeError):
            targets.announce(AgentSchedule.objects.get(pk=w["target"].schedule_id), _latest_slot(w))
    assert len(_raised()) == 1


def _creator_may(monkeypatch, why):
    from apps.harness import triggers
    monkeypatch.setattr(triggers, "refusal", lambda _s: why)


def test_a_slot_refused_for_its_creators_lost_access_waits_once_the_access_is_back(w, monkeypatch):
    """The slot was used up and nothing of the learner was at fault: the next one reads what is due."""
    from apps.harness import triggers
    from apps.harness.alerts import trigger as trigger_stopped
    _aimed_ago(w, days=16)
    s = AgentSchedule.objects.get(pk=w["target"].schedule_id)
    _creator_may(monkeypatch, "they left the workspace")
    with pytest.raises(triggers.TriggerRefused):
        schedule_turns.fire_schedule(s, _latest_slot(w))
    told = [r.subject_key for r in trigger_stopped.reconcile(timezone.now())]
    assert _raised() == [] and told == [f"trigger:{s.pk}"]          # that alert has it meanwhile
    _creator_may(monkeypatch, None)
    assert targets.has_new(w["target"]) and _raised() == []


def test_an_empty_slot_still_counts_after_its_event_is_pruned(w):
    from apps.events.models import Event
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w), sessions_due=False)
    Event.objects.all().delete()
    assert targets.has_new(w["target"]) and _raised() == []


def test_a_lost_start_after_an_excused_slot_is_told_with_no_event_to_read(w):
    from apps.events.models import Event
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w, back=1), sessions_due=False)
    _fired(w, _latest_slot(w), sessions_due=True)
    Event.objects.all().delete()
    assert len(_raised()) == 1


def test_a_slot_reported_again_that_then_lost_its_start_is_told(w):
    _aimed_ago(w, days=16)
    _fired(w, _latest_slot(w), sessions_due=False)
    _fired(w, _latest_slot(w), sessions_due=True)
    assert len(_raised()) == 1
