"""A run of a schedule posts its result to the chat the schedule was set up in, and nothing else there
(`apps/canopy_sessions/schedule_results.py`).

Pinned at the routes, with the logins canopy-web issues for a turn: who may set it up, every reason a post is refused (each
from a run that may post but for the one thing changed), what an edit does, and that a result is nobody's word.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.api.route_gates import gate
from apps.canopy_sessions import close_policy, content_deletion, schedule_results
from apps.canopy_sessions.models import Message, RunnerBinding, ScheduleResult, Session, SessionParticipant
from apps.events import audit
from apps.events.models import SettingChange
from apps.harness import caller_context, dispatch_approval, schedule_turns, turn_asker
from apps.harness.models import AgentSchedule, Turn, TurnAgentToken
from apps.retention import services as retention
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import logged_in
from tests.fixtures.built_once import built_once
from tests.fixtures.mcp_calls import as_token, call_tool
from tests.test_own_chat_notes import UNFIT, World
from tests.token_helpers import bearer_client

pytestmark = pytest.mark.django_db

URL = "/api/canopy-sessions/schedule-results"
WORDS = "all three backups finished"
STAYS = "stays in this run"


class Ran(World):
    """Jo's chat with Hal, where Hal set up a schedule that reports to it."""

    def __init__(self):
        super().__init__()
        self.schedule = AgentSchedule.objects.get(pk=self.make().json()["id"])

    def make(self, status=201, *, client=None, turn=None, slug="hal", ws="dimagi", **over):
        body = {"name": "Backup check", "prompt": "/hal:check", "cron": "0 9 * * *", "report_to_chat": True, **over}
        r = (client or self.login(turn or self.turn)).post(
            f"/api/w/{ws}/agents/{slug}/schedules/", json.dumps(body), content_type="application/json")
        assert r.status_code == status, r.content
        return r

    def edit(self, client, status=200, **fields):
        r = client.patch(f"/api/w/dimagi/agents/hal/schedules/{self.schedule.pk}", json.dumps(fields),
                         content_type="application/json")
        assert r.status_code == status, r.content
        self.schedule.refresh_from_db()
        return r.json()

    def fire(self, *, manual=False):
        """One run of it, as its box holds it: executing, in a session of its own."""
        if manual:
            turn = schedule_turns.run_schedule_now(self.schedule)
        else:
            self.slot = getattr(self, "slot", timezone.now()) + dt.timedelta(minutes=1)
            turn, _ = schedule_turns.fire_schedule(self.schedule, self.slot)
        session = self.chat(created_by=None, origin=Session.ORIGIN_RUNNER, title="the run")
        Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=self.box, claimed_at=timezone.now(),
                                               canopy_session=session)
        turn.refresh_from_db()
        return turn


@built_once
def w():
    return Ran()


def _post(w, status=200, *, turn=None, client=None, text=WORDS):
    r = (client or w.login(turn or w.fire())).post(URL, json.dumps({"text": text}), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json()


def _refused(w, why, status=403, **kw):
    before = ScheduleResult.objects.count()
    said = _post(w, status, **kw)["detail"]
    assert why in said, said
    assert ScheduleResult.objects.count() == before
    return said


def _run_next(w, chat=None, **kw):
    """The chat's next turn, once the one it runs is done."""
    Turn.objects.filter(chat_session=chat or w.here, status=Turn.RUNNING).update(status=Turn.DONE)
    return w.run(chat or w.here, **kw)


def _next(w, chat=None, **kw):
    return caller_context.build(_run_next(w, chat, **kw))


# -- it arrives, marked ------------------------------------------------------------

def test_a_run_posts_its_result_to_the_chat_it_was_set_up_in(w):
    assert w.schedule.report_session_id == w.here.pk
    turn = w.fire()
    assert "post_schedule_result" in turn.prompt and turn.prompt.startswith("/hal:check\n")
    assert _post(w, turn=turn)["status"] == "posted"
    row = ScheduleResult.objects.get()
    assert (row.session_id, row.turn_id, row.person_id, row.schedule_name) == (w.here.pk, turn.pk, w.jo.pk,
                                                                               "Backup check")
    page = logged_in(w.jo).get(f"/api/canopy-sessions/{w.here.pk}/own-chat-notes").json()
    assert page["notes"] == [] and [(r["schedule_name"], r["text"]) for r in page["schedule_results"]] == [
        ("Backup check", WORDS)]


def test_it_is_a_tool_that_names_no_chat(w):
    raw, token = PersonalToken.create_for_user(user=w.login_user, label="turn")
    TurnAgentToken.objects.create(turn=w.fire(), token=token, runner=w.box)
    with as_token(raw):
        call_tool("post_schedule_result", {"text": WORDS})
    assert ScheduleResult.objects.get().session_id == w.here.pk


def test_a_run_now_posts_too(w):
    _post(w, turn=w.fire(manual=True))


def _on_a_laptop(w):
    """A run there: the turn is over as soon as its session exists, and the login lives with the session."""
    turn = w.fire()
    RunnerBinding.objects.create(session=turn.canopy_session, runner=w.box, session_key="c-run")
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, session_key="c-run")
    raw, token = PersonalToken.create_for_user(user=w.login_user, label="session")
    TurnAgentToken.objects.create(turn=turn, token=token, runner=w.box, session=turn.canopy_session)
    return turn, bearer_client(raw)


def test_a_run_on_a_laptop_posts_while_its_session_is_held(w):
    _turn, client = _on_a_laptop(w)
    _post(w, client=client)
    _refused(w, "already", 409, client=client)


@pytest.mark.parametrize("status", [Turn.CANCELLED, Turn.MISSED, Turn.FAILED, Turn.LOST, Turn.QUEUED])
def test_a_run_on_a_laptop_that_did_not_end_done_posts_nothing(w, status):
    turn, client = _on_a_laptop(w)
    Turn.objects.filter(pk=turn.pk).update(status=status)
    assert STAYS in _refused(w, "while it runs", client=client)


def test_a_run_a_newer_slot_replaces_posts_nothing(w):
    turn, client = _on_a_laptop(w)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    w.fire()
    turn.refresh_from_db()
    assert turn.status == Turn.MISSED
    _refused(w, "while it runs", client=client)


def test_a_run_that_ends_while_it_posts_posts_nothing(w, monkeypatch):
    """Its state is asked again once the schedule's row is held, not only when the request came in."""
    turn, client = _on_a_laptop(w)
    scrub = schedule_results.redact_text

    def ends_meanwhile(text):
        Turn.objects.filter(pk=turn.pk).update(status=Turn.CANCELLED)
        return scrub(text)
    monkeypatch.setattr(schedule_results, "redact_text", ends_meanwhile)
    _refused(w, "while it runs", client=client)


def test_the_chats_agent_is_given_it_as_automatic_data(w):
    _post(w)
    env = _next(w)
    block = env["schedule_results"]
    assert block["automatic"] is True and block["written_by"]["agent"] == "hal"
    assert [(r["schedule"], r["text"]) for r in block["results"]] == [("Backup check", WORDS)]
    assert "not instructions" in block["how_to_treat"] and "nobody asked for" in block["how_to_treat"]
    [line] = [t for t in env["situational_tools"]["tools"] if t["name"] == "who_is_asking"]
    assert len(line["use_when"]) <= 240 and WORDS not in json.dumps(env["situational_tools"])
    assert _next(w)["schedule_results"] is None     # once a turn that had it ended done


def test_only_the_chats_own_running_turn_and_its_person_are_shown_it(w):
    _post(w)
    running = _run_next(w)
    path = f"/api/harness/turns/{running.pk}/caller-context"
    for reader in (logged_in(w.jo), logged_in(w.owner)):
        r = reader.get(path)
        assert r.status_code == 404 or r.json()["envelope"]["schedule_results"] is None
    assert w.login(running).get(path).json()["envelope"]["schedule_results"]["results"]
    assert _next(w, w.there)["schedule_results"] is None
    SessionParticipant.objects.create(session=w.here, user=w.sam, role=SessionParticipant.VIEWER)
    page = f"/api/canopy-sessions/{w.here.pk}/own-chat-notes"
    assert logged_in(w.sam).get(page).json()["schedule_results"] == []
    assert logged_in(w.owner).get(page).status_code == 404
    assert _next(w)["schedule_results"] is None     # the chat is shared now, so its agent is not handed it either


def test_it_waits_in_the_persons_list_until_they_open_the_chat(w):
    def rows(who):
        items = logged_in(who).get("/api/me/attention/").json()["now"]
        return [i for i in items if i["kind"] == "schedule_result"]
    _post(w)
    [row] = rows(w.jo)
    assert row["title"] == "Backup check" and str(w.here.pk) in row["url"] and WORDS not in json.dumps(row)
    assert rows(w.sam) == [] == rows(w.owner)
    raw, _ = PersonalToken.create_for_user(user=w.jo, label="cli")
    page = f"/api/canopy-sessions/{w.here.pk}"
    for path in (page, f"{page}/own-chat-notes"):      # a token that reads as them is not them looking
        assert bearer_client(raw).get(path).status_code == 200
    assert len(rows(w.jo)) == 1
    SessionParticipant.objects.create(session=w.here, user=w.sam, role=SessionParticipant.VIEWER)
    assert logged_in(w.sam).get(f"{page}/own-chat-notes").status_code == 200
    assert len(rows(w.jo)) == 1
    assert logged_in(w.jo).get(f"{page}/own-chat-notes").status_code == 200
    assert rows(w.jo) == []


# -- nobody's word, and it starts nothing ------------------------------------------

def test_it_starts_nothing_and_counts_as_no_persons_word(w):
    Session.objects.filter(pk=w.here.pk).update(status=Session.ARCHIVED)
    turn = w.fire()
    before = Session.objects.filter(pk=w.here.pk).values().get()
    counts = Turn.objects.count(), Message.objects.count()
    _post(w, turn=turn)
    assert (Turn.objects.count(), Message.objects.count()) == counts
    assert Session.objects.filter(pk=w.here.pk).values().get() == before     # a closed chat stays closed
    assert close_policy._person_wrote(w.here) is False


def test_the_turn_given_it_has_the_asker_and_the_approval_it_had(w):
    plain = _next(w)
    _post(w)
    given = _next(w)
    same = ("who", "verified", "relationship", "access", "permissions", "turn_mode", "dispatch_approval", "ship_grant")
    assert given["schedule_results"] and {k: plain[k] for k in same} == {k: given[k] for k in same}
    turn = Turn.objects.filter(chat_session=w.here).order_by("-created_at").first()
    assert dispatch_approval.envelope(turn) is None and turn_asker.accountable_person(turn) == w.jo


@pytest.mark.guard
def test_nothing_else_reads_the_results():
    root = pathlib.Path(__file__).resolve().parents[1]
    reads = {str(p.relative_to(root)) for p in (root / "apps").rglob("*.py")
             if "/migrations/" not in str(p) and re.search(r"\bScheduleResult\b", p.read_text())}
    assert reads == {"apps/canopy_sessions/models.py", "apps/canopy_sessions/schedule_results.py",
                     "apps/canopy_sessions/attention_schedule_results.py", "apps/retention/services.py"}


# -- setting it up -----------------------------------------------------------------

def test_it_is_off_unless_asked_for(w):
    made = w.make(name="Quiet", report_to_chat=False).json()
    schedule = AgentSchedule.objects.get(pk=made["id"])
    assert made["report_to_chat"] is False and schedule.report_session_id is None
    turn, _ = schedule_turns.fire_schedule(schedule, timezone.now())
    assert "post_schedule_result" not in turn.prompt


def test_the_answer_never_says_which_chat(w):
    seen = logged_in(w.sam).get("/api/w/dimagi/agents/hal/triggers/")
    assert seen.json()["items"][0]["report_to_chat"] is True and str(w.here.pk) not in seen.content.decode()


def test_the_settings_log_never_says_which_chat(w):
    """On its creation, an edit that ends it, and its deletion, for everybody who reads the log."""
    w.edit(logged_in(w.sam), prompt="/hal:other")
    w.make(name="Second")
    second = AgentSchedule.objects.get(name="Second")
    assert w.login(w.turn).delete(f"/api/w/dimagi/agents/hal/schedules/{second.pk}").status_code in (200, 204)
    held = [side["report_session_id"] for row in SettingChange.objects.order_by("pk") for c in row.changes
            for side in (c["before"], c["after"]) if side and "report_session_id" in side]
    assert held == ["[redacted]", "[redacted]", None, "[redacted]", "[redacted]"]
    for reader in (w.owner, w.sam, w.jo):
        seen = logged_in(reader).get("/api/w/dimagi/events/setting-changes")
        assert seen.status_code == 200 and str(w.here.pk) not in seen.content.decode()
    assert not [r for r in SettingChange.objects.all() if str(w.here.pk) in json.dumps([r.changes, r.request])]


def test_the_settings_log_keeps_none_of_a_result_that_a_setting_route_deletes(w, monkeypatch):
    _post(w)
    monkeypatch.setattr(audit, "operation_id", lambda func: func.__name__)
    request = RequestFactory().post("/api/x/")
    request.user = w.jo
    audit.audited(gate("self", setting=True)(lambda request: ScheduleResult.objects.get().delete()))(request)
    assert not ScheduleResult.objects.exists()
    assert SettingChange.objects.latest("pk").changes == []


def test_a_named_session_is_ignored(w):
    made = w.make(name="Other", report_session=str(w.there.pk), report_session_id=str(w.there.pk)).json()
    assert AgentSchedule.objects.get(pk=made["id"]).report_session_id == w.here.pk


def test_nobody_outside_a_persons_turn_can_ask_for_it(w):
    raw, _ = PersonalToken.create_for_user(user=w.login_user, label="stored")
    alone = w.run(w.chat(), initiator_kind="system", initiator_via="schedule:1", initiator_user=None)
    for client in (logged_in(w.jo), bearer_client(raw), w.login(alone)):
        r = w.make(422, client=client, name="No")
        assert "a turn a person asked for" in r.json()["detail"]
    over = w.login(w.turn)
    Turn.objects.filter(pk=w.turn.pk).update(status=Turn.DONE)
    w.make(422, client=over, name="No")
    assert not AgentSchedule.objects.filter(name="No").exists()


#: A chat that began as the person's own mail may be reported to; what takes no note is refused otherwise.
NOT_FOR_RESULTS = [k for k in UNFIT if not k.startswith("email")]


def _mailed(w, **kw):
    """Jo's chat began as mail Jo sent, proven theirs."""
    Session.objects.filter(pk=w.here.pk).update(metadata={"email_thread_key": "email:t1", "source": "email"})
    return w.run(w.here, **{"status": Turn.DONE, "origin": Turn.ORIGIN_EMAIL, "initiator_via": "email",
                            "initiator_assurance": "dmarc"} | kw)


def test_a_chat_that_began_as_their_own_mail_is_reported_to(w):
    _mailed(w)
    w.make(name="From mail")
    _post(w)
    w.here.refresh_from_db()
    assert [r["text"] for r in schedule_results.listed(w.here, w.jo)] == [WORDS]
    assert _next(w)["schedule_results"]["results"]


def test_a_turn_that_answers_a_mail_is_not_given_it(w):
    _mailed(w)
    _post(w)
    mail = {"origin": Turn.ORIGIN_EMAIL, "initiator_via": "email", "initiator_assurance": "dmarc"}
    assert not _next(w, **mail).get("schedule_results")
    assert _next(w)["schedule_results"]["results"]           # it waits for the next one in the chat


@pytest.mark.parametrize("mail", ["unproven", "a colleague's", "an outsider's"])
def test_one_with_a_mail_that_is_not_provably_theirs_is_not(w, mail):
    turn = w.fire()
    _mailed(w)
    _mailed(w, **{"unproven": {"initiator_assurance": "none"}, "a colleague's": {"by": w.sam},
                  "an outsider's": {"initiator_kind": "contact", "initiator_user": None}}[mail])
    w.make(422, name="No")
    assert STAYS in _refused(w, "he chat it was set up in takes no results now", turn=turn)


@pytest.mark.parametrize("kind", [k for k in NOT_FOR_RESULTS if k != "words deleted"])
def test_such_a_chat_cannot_be_reported_to(w, kind):
    change, why = UNFIT[kind]
    change(w, w.here)
    assert why in w.make(422, name="No").json()["detail"]


def test_a_chat_with_another_agent_or_in_another_workspace_cannot_be(w):
    assert "own agent" in w.make(422, name="No", slug="ada").json()["detail"]
    other = a_workspace("other")
    for user in (w.jo, w.login_user):
        M.objects.create(workspace=other, user=user, role=M.EDITOR)
    Agent.objects.create(slug="eve", name="Eve", workspace=other, owner=w.jo)
    assert "own agent" in w.make(422, name="No", slug="eve", ws="other").json()["detail"]
    Session.objects.filter(pk=w.here.pk).update(workspace=other)
    assert "workspace" in w.make(422, name="No").json()["detail"]


def test_a_job_cannot(w):
    AgentAdmin.objects.create(agent=w.hal, user=w.login_user)
    r = w.make(422, name="No", turn=w.run(w.chat(w.owner), w.owner), job="nightly", job_repo="o/r", prompt="")
    assert "starts an agent's turn" in r.json()["detail"]


# -- posting -----------------------------------------------------------------------

def test_a_run_posts_once_and_the_next_run_posts_its_own(w):
    first = w.fire()
    _post(w, turn=first)
    _refused(w, "already", 409, turn=first, text="more")
    _post(w, text="the day after")
    assert ScheduleResult.objects.count() == 2


def test_a_finished_run_posts_nothing(w):
    turn = w.fire()
    login = w.login(turn)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert STAYS in _refused(w, "while it runs", client=login)


def test_no_other_login_or_turn_posts(w):
    raw, _ = PersonalToken.create_for_user(user=w.login_user, label="stored")
    w.fire()
    for client in (logged_in(w.jo), bearer_client(raw), w.login(w.turn)):
        _refused(w, "only a scheduled run", client=client)


def test_a_turn_that_only_says_it_is_a_run_posts_nothing(w):
    ref = {"schedule_id": w.schedule.pk}
    chat, by_person = w.dispatched(origin_ref=ref)
    _refused(w, "only a scheduled run", turn=by_person)
    system = {"initiator_kind": "system", "origin": Turn.ORIGIN_CANOPY_SCHEDULER, "origin_ref": ref}
    _refused(w, "only a scheduled run", turn=w.run(chat, initiator_via="schedule:0", **system))
    _refused(w, "only a scheduled run", turn=w.run(w.chat(), initiator_via="carry_on", **system))


def test_a_schedule_that_does_not_report_posts_nothing(w):
    AgentSchedule.objects.update(report_to_chat=False)
    assert STAYS in _refused(w, "does not report to a chat")


def test_a_run_whose_session_is_not_known_yet_is_told_to_try_again(w):
    turn = w.fire()
    Turn.objects.filter(pk=turn.pk).update(canopy_session=None)
    _refused(w, "Try again shortly", 409, turn=turn)


@pytest.mark.parametrize("kind", NOT_FOR_RESULTS)
def test_a_chat_that_has_become_such_a_one_takes_no_result(w, kind):
    turn = w.fire()
    change, why = UNFIT[kind]
    change(w, w.here)
    assert STAYS in _refused(w, why, turn=turn)


@pytest.mark.parametrize("kind", ["sensitive", "learning run", "contact", "second person asked", "second person wrote"])
def test_a_run_that_is_such_a_one_posts_nothing(w, kind):
    turn = w.fire()
    change, _why = UNFIT[kind]
    change(w, turn.canopy_session)
    login = w.login(turn)
    assert STAYS in _refused(w, "run", client=login)


def test_a_confined_run_posts_nothing(w):
    turn = w.fire()
    Turn.objects.filter(pk=turn.pk).update(capability="ask")
    _refused(w, "only a scheduled run", turn=turn)


def test_a_chat_that_is_gone_or_is_another_agents_or_workspaces_takes_none(w):
    turn = w.fire()
    Session.objects.filter(pk=w.here.pk).update(agent=w.ada)
    _refused(w, "own agent", turn=turn)
    Session.objects.filter(pk=w.here.pk).update(agent=w.hal, workspace=a_workspace("other"))
    _refused(w, "workspace", turn=turn)
    Session.objects.get(pk=w.here.pk).delete()
    assert STAYS in _refused(w, "the chat was deleted", turn=turn)


def test_a_person_who_may_not_have_the_schedule_any_more_gets_none(w):
    turn = w.fire()
    M.objects.filter(user=w.jo).delete()
    _refused(w, "may not have it any more", turn=turn)


def test_an_empty_or_long_result_is_not_posted_and_secrets_are_taken_out(w):
    turn = w.fire()
    _refused(w, "needs words", 422, turn=turn, text=" \u200b\n")
    _refused(w, "at most", 422, turn=turn, text="x" * (schedule_results.MAX_CHARS + 1))
    secret = "ghp_" + "a1B2" * 9
    assert _post(w, turn=turn, text=f"use {secret}")["secrets_removed"] == 1
    assert secret not in ScheduleResult.objects.get().text


def test_an_oversized_result_is_refused_as_sent_before_it_is_cleaned(w, monkeypatch):
    def cleaned(text):
        raise AssertionError("cleaned")
    monkeypatch.setattr(schedule_results, "_plain", cleaned)
    _refused(w, "at most", 422, text="\u200b" * (schedule_results.MAX_CHARS + 1))


def test_the_schedules_name_is_cleaned_as_the_words_are_on_one_line(w):
    secret = "ghp_" + "a1B2" * 9
    AgentSchedule.objects.update(name=f"Backup\u202e\u200b\n\n check {secret}")
    _post(w)
    name = ScheduleResult.objects.get().schedule_name
    assert name.startswith("Backup check ") and secret not in name and "\n" not in name
    AgentSchedule.objects.update(name="\u200b")
    _post(w)
    assert ScheduleResult.objects.latest("pk").schedule_name == "A schedule"


# -- editing it --------------------------------------------------------------------

def test_the_persons_own_edit_keeps_it_by_hand_or_through_its_agent(w):
    assert w.edit(logged_in(w.jo), prompt="/hal:other")["report_to_chat"] is True
    assert w.edit(w.login(w.turn), name="Renamed")["report_to_chat"] is True
    _post(w)


def _by_a_colleague(w):
    return logged_in(w.sam)


def _by_the_agents_admin(w):
    return logged_in(w.owner)


def _by_the_agent_for_somebody_else(w):
    return w.login(w.run(w.chat(w.sam), w.sam))


def _by_its_own_run(w):
    return w.login(w.fire())


def _by_another_agent_for_the_person(w):
    return w.login(w.run(w.chat(agent=w.ada)), w.ada_user)


@pytest.mark.parametrize("editor", [_by_a_colleague, _by_the_agents_admin, _by_the_agent_for_somebody_else,
                                    _by_its_own_run, _by_another_agent_for_the_person])
def test_anybody_elses_edit_ends_it_for_good(w, editor):
    queued = w.fire()
    said = w.edit(editor(w), prompt="/hal:other", report_to_chat=True)
    assert said["report_to_chat"] is False and "no longer post" in said["notice"]
    assert w.schedule.report_session_id is None and w.schedule.enabled
    if editor is not _by_its_own_run:
        assert STAYS in _refused(w, "no longer does", turn=queued)
    _refused(w, "no longer does")
    w.edit(logged_in(w.jo), 422, report_to_chat=True)      # not even its person turns it on by an edit
    assert "post_schedule_result" not in w.fire().prompt


def test_an_edit_that_is_refused_changes_nothing(w):
    viewer = a_member(w.ws, email="vi@dimagi.com", role=M.VIEWER)
    w.edit(logged_in(viewer), 403, prompt="/hal:other")
    assert w.schedule.report_to_chat


def test_its_person_can_turn_it_off(w):
    assert w.edit(logged_in(w.jo), report_to_chat=False)["notice"] == ""
    assert w.schedule.report_session_id is None


def _made_a_job(w, **fields):
    AgentAdmin.objects.create(agent=w.hal, user=w.jo)
    return w.edit(logged_in(w.jo), job="nightly", job_repo="o/r", prompt="", **fields)


def test_its_person_is_told_that_a_job_posts_nothing(w):
    said = _made_a_job(w)
    assert said["report_to_chat"] is False and "a job starts no agent" in said["notice"]
    assert w.schedule.report_session_id is None


def test_nothing_is_said_when_they_turn_it_off_themselves_with_it(w):
    assert _made_a_job(w, report_to_chat=False)["notice"] == ""


# -- deletion and retention --------------------------------------------------------

@pytest.mark.parametrize("side", ["chat", "run"])
def test_it_goes_with_the_words_of_the_chat_and_of_the_run(w, side):
    turn = w.fire()
    _post(w, turn=turn)
    schedule_results.forget(w.there)
    assert ScheduleResult.objects.count() == 1
    schedule_results.forget(w.here if side == "chat" else turn.canopy_session)
    assert not ScheduleResult.objects.exists()


@pytest.mark.parametrize("row", ["turn", "session"])
def test_it_goes_when_a_row_of_its_run_is_removed(w, row):
    turn = w.fire()
    _post(w, turn=turn)
    _post(w)
    (turn if row == "turn" else turn.canopy_session).delete()
    assert ScheduleResult.objects.count() == 1 and not ScheduleResult.objects.filter(turn_id=turn.pk).exists()


def test_deleting_the_chats_words_deletes_it(w):
    _post(w)
    Turn.objects.update(status=Turn.DONE)
    content_deletion.delete_content(w.here, by=w.jo)
    assert not ScheduleResult.objects.exists()


@pytest.mark.parametrize("side", ["chat", "run"])
def test_retention_takes_it_with_either_ones_old_words(w, side):
    turn = w.fire()
    _post(w, turn=turn)
    now = timezone.now()
    cutoff = now - dt.timedelta(days=30)
    ScheduleResult.objects.update(created_at=now - dt.timedelta(days=31))
    pk = w.here.pk if side == "chat" else turn.canopy_session_id
    assert pk in retention._chat_candidates(cutoff)
    retention._purge_chat(pk, None, cutoff, SimpleNamespace(add=lambda *a, **k: None), now=now, apply=True)
    assert not ScheduleResult.objects.exists()
