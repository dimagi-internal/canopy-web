"""An agent ends its turn to wait for a pull request, and canopy starts the same conversation again, once
(`apps/canopy_sessions/pr_watches.py`).

Pinned at the route, with the logins canopy-web issues for a turn, and at the clock: what ends a wait and what does
not; one wake for each watch; none into a closed conversation; the woken turn answers to the person the work was for,
never more than a schedule they could set up; and a waiting conversation is not tidied away.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import child_signals, housekeeping, pr_watches, reaper
from apps.canopy_sessions.models import PullRequestWatch, Session, SessionParticipant
from apps.common import github_public
from apps.harness import turn_mode
from apps.harness.models import AgentSchedule, Runner, Turn, TurnAgentToken
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.built_once import built_once
from tests.token_helpers import bearer_client

pytestmark = pytest.mark.django_db

URL = "/api/canopy-sessions/pull-request-watches"
REPO = "acme/site"
LINK = "https://github.com/acme/site/pull/7"


class World:
    def __init__(self):
        ws = self.ws = a_workspace("dimagi")
        self.owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)
        self.editor = a_member(ws, email="ed@dimagi.com", role=M.EDITOR)
        self.viewer = a_member(ws, email="vi@dimagi.com", role=M.VIEWER)
        self.login_user = a_member(ws, email="hal@dimagi-ai.com", role=M.EDITOR)
        self.hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=self.owner, user=self.login_user)
        self.box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=self.owner, workspace=ws)

    def turn(self, by=None, *, chat=None, **kw):
        """A running turn in a conversation of its own: `by`'s, or one canopy started."""
        chat = chat or Session.objects.create(agent=self.hal, workspace=self.ws, title="Ship it", created_by=by)
        asked = (dict(initiator_kind="user", initiator_via="chat", initiator_assurance="session", initiator_user=by)
                 if by is not None else dict(initiator_kind="system", initiator_via="schedule:1"))
        return Turn.objects.create(chat_session=chat, prompt="x", idempotency_key=uuid.uuid4().hex,
                                   status=Turn.RUNNING, claimed_by=self.box, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                   **(asked | kw))

    def login(self, turn):
        raw, token = PersonalToken.create_for_user(user=self.login_user, label="turn")
        TurnAgentToken.objects.create(turn=turn, token=token, runner=self.box)
        return bearer_client(raw)


@built_once
def w():
    return World()


class GitHub:
    """What GitHub answers, by path. Anything not set is not public (404)."""

    def __init__(self):
        self.asked = []
        self.pages = {}
        self.page()
        self.events()

    def page(self, number=7, **kw):
        self.pages[f"/repos/{REPO}/pulls/{number}"] = {
            "state": "open", "merged": False, "mergeable_state": "blocked", "base": {"ref": "main"},
            "head": {"sha": "abc"}} | kw
        self.pages.setdefault(f"/repos/{REPO}/commits/abc/check-runs", {"check_runs": []})

    def events(self, *rows):
        """`(event, when)`, or `(event, when, number)`, oldest first."""
        self.pages[f"/repos/{REPO}/issues/events"] = [
            {"event": r[0], "created_at": r[1].isoformat(), "issue": {"number": r[2] if len(r) > 2 else 7}}
            for r in reversed(rows)]

    def checks(self, *runs):
        self.pages[f"/repos/{REPO}/commits/abc/check-runs"] = {"check_runs": list(runs)}

    def deploys(self, *runs):
        self.pages[f"/repos/{REPO}/actions/workflows/deploy-labs.yml/runs"] = {"workflow_runs": list(runs)}

    def __call__(self, path, params):
        self.asked.append(path)
        body = self.pages.get(path)

        class Answer:
            status_code = 200 if body is not None else 404
            headers = {}

            def json(self):
                return body
        return Answer()


@pytest.fixture
def github(monkeypatch):
    fake = GitHub()
    monkeypatch.setattr(github_public, "_raw_get", fake)
    monkeypatch.setattr(github_public, "FRESH_S", 0)  # `_tick` moves the clock, not the cache's
    return fake


def _watch(client, status=200, **kw):
    r = client.post(URL, json.dumps({"repo": REPO, "number": 7} | kw), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json()


def _done(turn):
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, finished_at=timezone.now())


def _wakes(turn):
    return list(Turn.objects.filter(chat_session=turn.chat_session, initiator_via=pr_watches.VIA))


def _tick(minutes=0):
    """The clock, `minutes` from now."""
    return pr_watches.tick(now=timezone.now() + dt.timedelta(minutes=minutes))


def _run(run_id, created, *, conclusion="success", ended=None, **kw):
    return {"id": run_id, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "head_branch": "main", "created_at": created.isoformat(), "html_url": f"https://github.com/run/{run_id}",
            "updated_at": (ended or created + dt.timedelta(minutes=10)).isoformat()} | kw


# -- the wake ----------------------------------------------------------------------

def test_a_merge_starts_the_same_conversation_once_for_the_person_it_worked_for(w, github):
    turn = w.turn(w.editor)
    said = _watch(w.login(turn))
    assert said["watching"] is True and said["link"] == LINK
    _done(turn)
    assert _tick(5) == [] and _wakes(turn) == []

    github.events(("removed_from_merge_queue", timezone.now()), ("merged", timezone.now()))
    _tick(10)
    [woken] = _wakes(turn)
    assert LINK in woken.prompt and "is merged" in woken.prompt
    assert (woken.initiator_kind, woken.initiator_user, woken.status) == ("system", w.editor, Turn.QUEUED)
    # Bounded by that person, as a schedule of theirs is: an editor's work is never auto.
    w.hal.turn_mode = "auto"
    w.hal.save()
    assert turn_mode.for_turn(Turn.objects.get(pk=woken.pk), fresh=True).mode == "manual"

    _tick(20)
    _tick(60 * 30)
    assert len(_wakes(turn)) == 1
    watch = PullRequestWatch.objects.get()
    assert (watch.outcome, watch.woke) == ("merged", woken)


@pytest.mark.parametrize("change, outcome", [
    (lambda g, now: g.events(("closed", now)), "closed"),
    (lambda g, now: g.events(("added_to_merge_queue", now), ("removed_from_merge_queue", now)), "left_queue"),
    (lambda g, now: g.events(("auto_merge_enabled", now), ("auto_merge_disabled", now)), "left_queue"),
    (lambda g, now: g.page(mergeable_state="dirty"), "conflict"),
    (lambda g, now: g.checks({"name": "t", "status": "completed", "conclusion": "failure", "html_url": "https://x/1"}),
     "check_failed"),
])
def test_every_other_way_it_can_end_wakes_the_conversation_and_says_which(w, github, change, outcome):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    change(github, timezone.now())
    _tick(15)
    [woken] = _wakes(turn)
    assert PullRequestWatch.objects.get().outcome == outcome
    assert pr_watches._SAYS[outcome] in woken.prompt


@pytest.mark.parametrize("change", [
    lambda g, now: g.events(("removed_from_merge_queue", now - dt.timedelta(hours=1)), ("added_to_merge_queue", now)),
    lambda g, now: g.events(("removed_from_merge_queue", now), ("auto_merge_enabled", now)),
    lambda g, now: g.events(("merged", now, 8), ("closed", now, 8)),
    lambda g, now: g.events(("closed", now - dt.timedelta(hours=1)), ("reopened", now)),
    lambda g, now: g.checks({"name": "t", "status": "completed", "conclusion": "failure"},
                            {"name": "u", "status": "in_progress"}),
    lambda g, now: g.checks({"name": "t", "status": "completed", "conclusion": "failure", "started_at": "2026-01-01"},
                            {"name": "t", "status": "completed", "conclusion": "success", "started_at": "2026-01-02"}),
    lambda g, now: g.pages.clear(),
])
def test_a_pull_request_still_on_its_way_wakes_nobody(w, github, change):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    change(github, timezone.now())
    _tick(15)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().ended_at is None


def test_a_pull_request_between_the_queue_and_its_merge_is_given_a_moment(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.events(("removed_from_merge_queue", timezone.now() + dt.timedelta(minutes=4)))
    _tick(5)
    assert _wakes(turn) == []
    _tick(9)
    assert len(_wakes(turn)) == 1


def test_a_deploy_that_began_after_the_merge_ends_the_wait(w, github):
    merged = timezone.now() - dt.timedelta(minutes=30)
    github.page(state="closed", merged=True, merged_at=merged.isoformat())
    turn = w.turn(w.owner)
    assert _watch(w.login(turn), until="deployed")["watching"] is True
    early = _run(1, merged - dt.timedelta(minutes=20), ended=merged + dt.timedelta(minutes=2))
    github.pages[f"/repos/{REPO}/actions/runs/1/jobs"] = {
        "jobs": [{"started_at": (merged - dt.timedelta(minutes=19)).isoformat()}]}
    later = merged + dt.timedelta(minutes=5)
    github.deploys(early, _run(2, later, conclusion="cancelled"), _run(3, later, conclusion=None),
                   _run(4, later, head_branch="other"))
    _tick(1)
    assert _wakes(turn) == []
    github.deploys(early, _run(3, later))
    _tick(6)
    [woken] = _wakes(turn)
    assert "https://github.com/run/3" in woken.prompt and "canopy wait deploy 7" in woken.prompt


@pytest.mark.parametrize("runs, outcome", [
    (lambda at: [_run(1, at, conclusion="failure")], "deploy_failed"), (lambda at: [], "no_deploy")])
def test_a_failed_deploy_and_one_nobody_started_are_told_too(w, github, runs, outcome):
    merged = timezone.now()
    github.page(state="closed", merged=True, merged_at=merged.isoformat())
    turn = w.turn(w.owner)
    _watch(w.login(turn), until="deployed")
    github.deploys(*runs(merged + dt.timedelta(minutes=1)))
    _tick(20)
    assert len(_wakes(turn)) == 1 and PullRequestWatch.objects.get().outcome == outcome


def test_the_time_limit_wakes_it_even_when_github_says_nothing(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn), hours=1)
    github.pages.clear()
    _tick(59)
    assert _wakes(turn) == []
    _tick(60)
    [woken] = _wakes(turn)
    assert "the time you gave the wait is up" in woken.prompt


# -- one watch, one wake -------------------------------------------------------------

def test_setting_it_again_changes_the_one_wait_and_stopping_it_ends_it(w, github):
    turn = w.turn(w.owner)
    agent = w.login(turn)
    first, again = _watch(agent, hours=1), _watch(agent, hours=5)
    assert first["expires_at"] < again["expires_at"]
    assert PullRequestWatch.objects.count() == 1
    r = agent.post(f"{URL}/stop", json.dumps({"repo": "Acme/Site", "number": 7}), content_type="application/json")
    assert r.json() == {"stopped": True}
    _tick(60 * 24)
    assert _wakes(turn) == []


def test_a_conversation_waits_for_no_more_than_ten(w, github):
    agent = w.login(w.turn(w.owner))
    for n in range(1, pr_watches.MAX_LIVE + 2):
        github.page(n)
    for n in range(1, pr_watches.MAX_LIVE + 1):
        _watch(agent, number=n)
    _watch(agent, status=409, number=pr_watches.MAX_LIVE + 1)


def test_nothing_left_to_wait_for_is_answered_at_once(w, github):
    github.page(state="closed", merged=True, merged_at=timezone.now().isoformat())
    said = _watch(w.login(w.turn(w.owner)))
    assert (said["watching"], said["outcome"]) == (False, "merged")
    assert not PullRequestWatch.objects.exists()


def test_a_wake_that_fails_is_tried_again_and_still_comes_once(w, github, monkeypatch):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.events(("merged", timezone.now()))
    real = pr_watches.send_paths.send_from

    def down(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("down")
    monkeypatch.setattr(pr_watches.send_paths, "send_from", down)
    _tick(5)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().ended_at is None
    monkeypatch.setattr(pr_watches.send_paths, "send_from", real)
    _tick(10)
    assert len(_wakes(turn)) == 1


# -- who may, and for whom -------------------------------------------------------------

def test_a_closed_conversation_is_not_opened_again(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    Session.objects.filter(pk=turn.chat_session_id).update(status=Session.ARCHIVED)
    github.events(("merged", timezone.now()))
    _tick(5)
    assert _wakes(turn) == []
    assert Session.objects.get(pk=turn.chat_session_id).status == Session.ARCHIVED
    assert PullRequestWatch.objects.get().outcome == "session_closed"


def test_only_the_agents_running_turn_sets_one(w, github):
    turn = w.turn(w.owner)
    agent = w.login(turn)
    person, stored = (bearer_client(PersonalToken.create_for_user(user=u, label="mine")[0])
                      for u in (w.owner, w.login_user))
    _watch(person, status=403)
    _watch(stored, status=403)
    _done(turn)
    _watch(agent, status=403)
    assert not PullRequestWatch.objects.exists()


def test_someone_who_could_not_set_up_a_schedule_is_not_worked_for_later(w, github):
    """Asked for by a viewer, and by an editor who is one no longer when it merges."""
    _watch(w.login(w.turn(w.viewer)), status=403)
    turn = w.turn(w.editor)
    _watch(w.login(turn))
    M.objects.filter(user=w.editor).update(role=M.VIEWER)
    github.events(("merged", timezone.now()))
    _tick(5)
    assert _wakes(turn) == []
    assert "may no longer direct" in PullRequestWatch.objects.get().not_woken


def test_someone_let_out_of_a_chat_is_not_worked_for_in_it(w, github):
    chat = Session.objects.create(agent=w.hal, workspace=w.ws, title="Ship it", created_by=w.owner)
    seat = SessionParticipant.objects.create(session=chat, user=w.editor, role=SessionParticipant.EDITOR)
    turn = w.turn(w.editor, chat=chat)
    _watch(w.login(turn))
    seat.delete()
    github.events(("merged", timezone.now()))
    _tick(5)
    assert _wakes(turn) == [] and "may not write" in PullRequestWatch.objects.get().not_woken


def test_an_editors_scheduled_run_goes_on_for_that_editor(w, github):
    turn = w.turn(initiator_user=w.editor)
    _watch(w.login(turn))
    github.events(("merged", timezone.now()))
    _tick(5)
    [woken] = _wakes(turn)
    assert woken.initiator_user == w.editor


def test_a_turn_nobody_is_behind_goes_on_as_the_agent_itself(w, github):
    turn = w.turn()
    _watch(w.login(turn))
    github.events(("merged", timezone.now()))
    _tick(5)
    [woken] = _wakes(turn)
    assert woken.initiator_user == w.login_user


@pytest.mark.parametrize("behind", [
    lambda w: {"initiator_user": w.editor},                                       # set up by someone who is gone
    lambda w: {"initiator_kind": "agent", "origin_ref": {"on_behalf_of": {"user_id": w.editor.pk}}},
    lambda w: {"initiator_kind": "contact", "initiator_via": "email"},
    lambda w: {"initiator_kind": "user", "initiator_user": w.owner, "initiator_assurance": "unverified"},
])
def test_the_agents_own_authority_never_stands_in_for_someone_behind_the_turn(w, github, behind):
    fields = behind(w)
    turn = w.turn(**fields)
    w.editor.is_active = False
    w.editor.save()
    _watch(w.login(turn), status=403)


def test_a_private_repository_is_refused_with_what_to_do_instead(w, github):
    github.pages.clear()
    assert "canopy wait" in _watch(w.login(w.turn(w.owner)), status=422)["detail"]


# -- a waiting conversation is not finished ----------------------------------------------

def test_a_waiting_conversation_is_not_tidied_away(w, github):
    turn = w.turn(turn_mode="auto")
    chat = turn.chat_session
    Turn.objects.filter(pk=turn.pk).update(turn_mode="auto")
    Session.objects.filter(pk=chat.pk).update(close_when_finished=True)
    _watch(w.login(turn))
    _done(turn)
    waiting = Session.objects.filter(housekeeping.candidates_q(), pk=chat.pk)
    assert not waiting.exists()
    assert "waiting for a pull request" in housekeeping._why_not(Session.objects.get(pk=chat.pk))
    PullRequestWatch.objects.update(ended_at=timezone.now())
    assert waiting.exists()


def test_a_waiting_child_is_neither_an_orphan_nor_reported_as_quiet(w, github, monkeypatch):
    parent = w.turn(w.owner)
    child = Session.objects.create(agent=w.hal, workspace=w.ws, title="Child", ownership="managed",
                                   parent_session=parent.chat_session, parent_turn=parent)
    turn = w.turn(w.owner, chat=child)
    _watch(w.login(turn))
    for t in (turn, parent):
        _done(t)
    turn.refresh_from_db()
    monkeypatch.setattr(child_signals.judging, "classify", lambda *a, **kw: ("inert", "done"))
    monkeypatch.setattr(child_signals, "_reply_landed", lambda *a, **kw: True)

    def seen():
        return ([r.session.pk for r in reaper.reap(dry_run=True, ignore_ttl=True)],
                child_signals.tell_idle(Session.objects.get(pk=child.pk), turn))
    assert seen() == ([], None)
    PullRequestWatch.objects.update(ended_at=timezone.now())
    reaped, told = seen()
    assert reaped == [child.pk] and told is not None


# -- reading GitHub cheaply -----------------------------------------------------------------

def test_one_request_answers_for_every_watched_pull_request_and_the_hour_is_bounded(w, github):
    agent = w.login(w.turn(w.owner))
    for n in range(1, 9):
        github.page(n)
        _watch(agent, number=n)
    github.asked.clear()
    github.events(*[("merged", timezone.now(), n) for n in range(1, 9)])
    _tick(4)
    assert github.asked == [f"/repos/{REPO}/issues/events"]
    assert not PullRequestWatch.objects.filter(ended_at=None).exists()

    PullRequestWatch.objects.update(ended_at=None)
    github.events()
    github.asked.clear()
    for minute in range(5, 65):
        _tick(minute)
    assert 0 < len(github.asked) <= pr_watches.PER_HOUR + 2 * pr_watches.BURST
    assert len(set(github.asked)) >= 9                                     # and every one of them still gets its turn


def test_nobody_asks_once_the_hours_allowance_is_nearly_gone(monkeypatch):
    asked = []

    class Answer:
        status_code = 200
        headers = {"X-RateLimit-Remaining": str(github_public.KEEP_LEFT), "X-RateLimit-Reset": "0"}

        def json(self):
            return {"path": asked[-1]}

    monkeypatch.setattr(github_public, "_raw_get", lambda path, params: asked.append(path) or Answer())
    assert github_public.get("/a") == {"path": "/a"} == github_public.get("/a")
    with pytest.raises(github_public.Unread):
        github_public.get("/b")
    assert asked == ["/a"]


def test_the_wake_asks_no_more_of_the_person_than_their_schedule_would(w):
    """The rule is the schedule's own (`triggers.refusal`), not a copy of it."""
    turn = w.turn(w.editor)
    unsaved = AgentSchedule(agent=w.hal, created_by=w.editor, kind=AgentSchedule.CRON)
    assert pr_watches.triggers.refusal(unsaved) is None is pr_watches.refusal(turn.chat_session, w.editor)
    assert pr_watches.triggers.refusal(AgentSchedule(agent=w.hal, created_by=w.viewer, kind=AgentSchedule.CRON))
    assert pr_watches.refusal(turn.chat_session, w.viewer)
