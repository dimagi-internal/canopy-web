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
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import plain
from apps.canopy_sessions import child_signals, close_policy, control, housekeeping, judging, pr_watches, reaper
from apps.canopy_sessions.models import (
    Message,
    PullRequestWatch,
    RunnerBinding,
    Session,
    SessionHandoff,
    SessionParticipant,
)
from apps.common import github_public
from apps.events.models import Event
from apps.harness import caller_context, riders, routing, session_sync, turn_mode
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
RUNS = f"/repos/{REPO}/actions/runs"
RULES = f"/repos/{REPO}/rules/branches/main"


def _checks_of(number=7):
    return f"/repos/{REPO}/commits/refs/pull/{number}/head/check-runs"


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
                                   status=Turn.RUNNING, claimed_by=self.box,
                                   **({"origin": Turn.ORIGIN_CANOPY_WEB_CHAT} | asked | kw))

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
        self.left_out = set()
        self.pages = {RUNS: {"workflow_runs": []}}
        self.requires("t")
        self.page()
        self.events()

    def page(self, number=7, **kw):
        self.pages[f"/repos/{REPO}/pulls/{number}"] = {
            "state": "open", "merged": False, "mergeable_state": "blocked", "base": {"ref": "main"},
            "head": {"sha": "abc"}} | kw
        self.pages.setdefault(_checks_of(number), {"check_runs": []})

    def requires(self, *names):
        """What the base branch's rules say a pull request must pass."""
        self.pages[RULES] = [{"type": "deletion"}, {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": n} for n in names]}}]

    def events(self, *rows):
        """`(event, when)`, or `(event, when, number)`, oldest first."""
        self.pages[f"/repos/{REPO}/issues/events"] = [
            {"event": r[0], "created_at": r[1].isoformat(), "issue": {"number": r[2] if len(r) > 2 else 7}}
            for r in reversed(rows)]

    def checks(self, *runs, number=7):
        self.pages[_checks_of(number)] = {"check_runs": list(runs)}

    def fails(self, *checks, number=7, run_id=1, sha="abc", attempt=1, conclusion="failure", listed=True):
        """A workflow run on the pull request's commit `sha` ended red (or still goes, without a conclusion), leaving
        `checks`. `listed=False`: GitHub leaves it out when asked for the failed ones only, as it did a real one."""
        self.checks(*checks, number=number)
        if not listed:
            self.left_out.add(run_id)
        self.pages[RUNS]["workflow_runs"].insert(0, {
            "id": run_id, "run_attempt": attempt, "head_sha": sha, "conclusion": conclusion,
            "status": "completed" if conclusion else "in_progress", "path": ".github/workflows/ci.yml",
            "pull_requests": [{"number": number, "head": {"sha": "abc"}, "base": {"ref": "main"}}]})

    def deploys(self, *runs):
        self.pages[f"/repos/{REPO}/actions/workflows/deploy-labs.yml/runs"] = {"workflow_runs": list(runs)}

    def __call__(self, path, params):
        self.asked.append(path)
        body = self.pages.get(path)
        if path == RUNS and (params or {}).get("status"):
            body = {"workflow_runs": [run for run in body["workflow_runs"] if run["id"] not in self.left_out
                                      and params["status"] in (run["status"], run["conclusion"])]}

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


def _tick(minutes=0, *, still_at_work=False):
    """The clock, `minutes` from now, the agent having ended its turn after it set the wait."""
    if not still_at_work:
        Turn.objects.filter(status=Turn.RUNNING).update(status=Turn.DONE, finished_at=timezone.now())
    return pr_watches.tick(now=timezone.now() + dt.timedelta(minutes=minutes))


def _check(name="t", conclusion="failure", at="10:00", done="10:05", suite=1):
    """One check, as GitHub lists it; still running without a conclusion."""
    return {"name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "started_at": f"2026-01-01T{at}:00Z", "completed_at": f"2026-01-01T{done}:00Z" if conclusion else None,
            "html_url": f"https://x/{name}", "check_suite": {"id": suite}}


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
    lambda g, now: g.fails(_check(), _check(conclusion="success", at="10:06", done="10:09")),   # passed when run again
    lambda g, now: g.fails(_check("u"), _check()) or g.requires("other"),                       # none that holds it
    lambda g, now: g.fails(_check(), sha="old") or g.checks(),                                  # a commit since replaced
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
    _tick(6)  # asked again once the moment is over, not a whole round later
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


# -- a failed check ------------------------------------------------------------------

def _minutes_to_wake(turn, start, limit=60):
    """The clock ticks every minute from `start`: how many until `turn`'s conversation is started again."""
    for minute in range(start, start + limit):
        _tick(minute)
        if _wakes(turn):
            return minute - start
    return None


def _others(w, github, waits):
    """`waits` other conversations' waits for open pull requests, and one for a deploy that is under way."""
    merged = timezone.now()
    github.page(20, state="closed", merged=True, merged_at=merged.isoformat())
    _watch(w.login(w.turn(w.owner)), number=20, until="deployed")
    github.deploys(_run(1, merged + dt.timedelta(minutes=1), conclusion=None))
    for n in range(30, 30 + waits):
        github.page(n)
        _watch(w.login(w.turn(w.owner)), number=n)


@pytest.mark.parametrize("state", ["blocked", "unknown"])  # unknown: main moved, and GitHub has not worked it out yet
def test_a_failed_check_is_told_within_minutes_whatever_github_says_of_the_merge(w, github, state):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.page(mergeable_state=state)
    for minute in range(1, 4):
        _tick(minute)
    github.fails(_check())
    assert _minutes_to_wake(turn, 4) <= 4
    [woken] = _wakes(turn)
    assert "failed a check it must pass" in woken.prompt and "https://x/t" in woken.prompt


@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("waits", [2, 4, 9])
def test_a_failed_check_is_told_within_minutes_on_a_busy_evening(w, github, waits, ended, monkeypatch):
    """With other waits and a deploy, whether its run has ended or not: what answers for everyone is read first."""
    now = timezone.now()        # only `_tick` moves it: the seconds a slow machine adds put a read in the next minute
    monkeypatch.setattr(timezone, "now", lambda: now)
    _others(w, github, waits)
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.fails(_check(conclusion=None), conclusion=None)
    github.asked.clear()
    for minute in range(1, 60):
        _tick(minute)
    github.pages[RUNS]["workflow_runs"].clear()
    github.fails(_check(), _check("slow", None), conclusion="failure" if ended else None, listed=False)
    assert _minutes_to_wake(turn, 60) <= (7 if ended else 11)
    assert len(github.asked) <= pr_watches.PER_HOUR * 69 / 60 + 2 * pr_watches.BURST


def test_a_failed_run_github_leaves_out_of_its_failed_ones_is_told_as_soon(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    for minute in range(1, 4):
        _tick(minute)
    github.fails(_check(), listed=False)
    assert _minutes_to_wake(turn, 4) <= 4


def test_a_check_that_holds_the_merge_is_told_while_its_run_still_goes(w, github):
    """GitHub calls the run failed only once its last job is done."""
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.fails(_check("slow", None), conclusion=None)
    for minute in range(1, 6):
        _tick(minute)
    github.checks(_check(), _check("slow", None))
    assert _minutes_to_wake(turn, 6) <= 5


def test_a_conflict_is_still_told_on_a_busy_evening(w, github):
    """The one-by-one reads give way, and still come round."""
    _others(w, github, 9)
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    for minute in range(1, 60):
        _tick(minute)
    github.page(mergeable_state="dirty")
    assert _minutes_to_wake(turn, 60) <= 45


def test_a_failure_being_run_again_wakes_nobody_until_it_fails_again(w, github):
    """As GitHub lists a run's second attempt: both attempts, and the last check only once those before it are done."""
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    first = [_check("part", at="10:00", done="10:04"), _check("t", at="10:05", done="10:06"),
             _check("report", "skipped", at="10:07", done="10:07")]
    github.fails(*first)
    github.checks(*first, _check("part", None, at="10:08"))
    for minute in range(1, 20):
        _tick(minute)
    github.checks(*first, _check("part", at="10:08", done="10:12"))
    for minute in range(20, 40):
        _tick(minute)
    assert _wakes(turn) == []
    github.pages[RUNS]["workflow_runs"].clear()
    github.fails(*first, _check("part", at="10:08", done="10:12"), _check("t", at="10:13", done="10:14"),
                 _check("report", "skipped", at="10:15", done="10:15"), attempt=2)
    assert _minutes_to_wake(turn, 40) <= 4


def test_a_cancelled_check_replaced_by_a_new_run_wakes_nobody(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.checks(_check("part", "cancelled"), _check("t", "cancelled"), _check("part", None, at="10:01", suite=2))
    for minute in range(1, 40):
        _tick(minute)
    assert _wakes(turn) == []


def test_a_failure_that_holds_nothing_is_looked_into_once(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.page(mergeable_state="unstable")
    github.fails(_check("optional"), _check(conclusion="success"))
    github.asked.clear()
    for minute in range(1, 60):
        _tick(minute)
    assert _wakes(turn) == [] and github.asked.count(_checks_of()) <= 3  # that once, and now and then in case


def test_a_wake_for_a_failed_check_that_did_not_go_through_is_tried_again_soon(w, github, monkeypatch):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.fails(_check())
    with monkeypatch.context() as down:
        down.setattr(pr_watches.send_paths, "send_from", lambda *a, **kw: 1 / 0)
        _tick(1)
    assert _wakes(turn) == []
    assert _minutes_to_wake(turn, 2) <= 4


def test_a_check_that_has_already_failed_is_told_at_once(w, github):
    turn = w.turn(w.owner)
    agent = w.login(turn)
    _watch(agent)
    github.checks(_check())
    said = _watch(agent)
    assert (said["watching"], said["outcome"]) == (False, "check_failed") and "https://x/t" in said["note"]
    _tick(60 * 24)
    assert _wakes(turn) == []  # nor is it told again by the wait it had


def test_the_answer_is_about_the_commit_just_pushed_not_one_read_a_moment_ago(w, github, monkeypatch):
    monkeypatch.setattr(github_public, "FRESH_S", 60)
    agent = w.login(w.turn(w.owner))
    github.checks(_check())
    assert _watch(agent)["watching"] is False
    github.checks(_check(conclusion=None))
    assert _watch(agent)["watching"] is True


def test_github_cannot_answer_a_new_wait_from_its_own_copy_of_a_minute_ago(w, github, monkeypatch):
    """GitHub hands anyone who asks without a login the same answer to the same address for a minute: after a push, the
    commit before it and its failed check."""
    monkeypatch.setattr(github_public, "FRESH_S", 60)
    kept: dict = {}

    def through_a_cache(path, params):
        return kept.setdefault((path, json.dumps(params)), github(path, params))
    monkeypatch.setattr(github_public, "_raw_get", through_a_cache)
    agent = w.login(w.turn(w.owner))
    github.checks(_check())
    assert _watch(agent)["watching"] is False
    github.checks(_check(conclusion=None))
    assert _watch(agent)["watching"] is True


@pytest.mark.parametrize("checks", [
    [_check(conclusion=None)], [_check("optional"), _check(conclusion="success")],
    [_check(), _check("t", None, at="10:06")]])
def test_a_wait_is_set_while_nothing_that_holds_it_has_failed(w, github, checks):
    github.checks(*checks)
    assert _watch(w.login(w.turn(w.owner)))["watching"] is True


def test_a_wait_is_set_when_the_checks_cannot_be_read(w, github):
    github.pages.pop(_checks_of())
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.checks(_check())
    _tick(1)  # and they are read as soon as they can be
    assert len(_wakes(turn)) == 1


def test_a_check_required_by_classic_branch_protection_counts_too(w, github):
    github.requires()
    github.pages[f"/repos/{REPO}/branches/main"] = {"protection": {"required_status_checks": {"contexts": ["t"]}}}
    github.checks(_check())
    assert _watch(w.login(w.turn(w.owner)))["outcome"] == "check_failed"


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


def test_waits_that_are_over_and_only_kept_do_not_count_among_the_ten(w, github):
    turn = w.turn(w.owner)
    client = w.login(turn)
    for number in range(1, 21):
        github.page(number)
    for number in range(1, 11):
        _watch(client, number=number)
    github.events(*(("merged", timezone.now(), number) for number in range(1, 11)))
    _tick(5, still_at_work=True)
    assert PullRequestWatch.objects.filter(ended_at=None, outcome="merged").count() == 10
    for number in range(11, 21):
        _watch(client, number=number)
    _watch(client, number=20)               # one that still goes may be set again
    github.page(1)
    _watch(client, status=409, number=1)    # and one that is over would be the eleventh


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


# -- what the conversation has seen already ------------------------------------------------

def _post(client, what, status=200, **body):
    r = client.post(f"{URL}/{what}", json.dumps({"repo": REPO, "number": 7} | body), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json().get("stopped")


def _merged_while_at_work(w, github, *, until="merged", **turn):
    """The wait ends while the turn that set it still runs: `(the turn, its login)`."""
    turn = w.turn(w.owner, **turn)
    client = w.login(turn)
    _watch(client, until=until)
    github.events(("merged", timezone.now()))
    _tick(5, still_at_work=True)
    return turn, client


@pytest.mark.parametrize("how, body", [("stop", {}), ("seen", {"until": "merged"}), ("seen", {"until": "deployed"})])
def test_a_merge_the_agent_saw_in_the_turn_that_waited_starts_no_other(w, github, how, body):
    """canopy read the merge first, so its message stood in the queue when the agent took the wait back."""
    turn, client = _merged_while_at_work(w, github)
    assert _post(client, how, **body) is True
    _tick(8)
    _tick(60 * 24)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().outcome == "stopped"


def test_a_merge_the_agent_did_not_see_is_told_when_its_turn_ends(w, github):
    turn, _client = _merged_while_at_work(w, github)
    chat = Session.objects.filter(housekeeping.candidates_q(), pk=turn.chat_session_id)
    assert _wakes(turn) == [] and not chat.exists()
    github.events()                     # a busy repository: GitHub lists the newest hundred only
    asked = len(github.asked)
    _tick(6)
    [woken] = _wakes(turn)
    assert "is merged" in woken.prompt and len(github.asked) == asked
    _tick(7)
    assert len(_wakes(turn)) == 1


def test_what_it_ended_with_is_kept_too(w, github):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    github.fails(_check())
    _tick(5, still_at_work=True)
    github.checks()
    _tick(6)
    assert "https://x/t" in _wakes(turn)[0].prompt


def test_a_merge_seen_leaves_the_wait_for_the_deploy(w, github):
    turn, client = _merged_while_at_work(w, github, until="deployed")
    assert _post(client, "seen", until="merged") is False
    assert _post(client, "seen", until="deployed", workflow="other.yml") is False
    github.deploys(_run(3, timezone.now() + dt.timedelta(minutes=6)))
    _tick(20)
    assert "https://github.com/run/3" in _wakes(turn)[0].prompt
    _post(client, "seen", status=422)
    _post(client, "seen", status=422, until="closed")


def test_a_deploy_seen_takes_back_the_wait_for_it(w, github):
    turn, client = _merged_while_at_work(w, github, until="deployed")
    github.deploys(_run(3, timezone.now() + dt.timedelta(minutes=6)))
    _tick(20, still_at_work=True)
    assert PullRequestWatch.objects.get().outcome == "deployed"
    assert _post(client, "seen", until="deployed") is True
    _tick(21)
    assert _wakes(turn) == []


def test_only_the_agents_running_turn_says_what_it_saw(w, github):
    turn, client = _merged_while_at_work(w, github)
    person = bearer_client(PersonalToken.create_for_user(user=w.owner, label="mine")[0])
    _post(person, "seen", status=403, until="merged")
    assert _post(w.login(w.turn(w.owner)), "seen", until="merged") is False         # another conversation's
    _done(turn)
    _post(client, "seen", status=403, until="merged")
    _tick(6)
    assert len(_wakes(turn)) == 1


def test_setting_a_wait_again_that_is_over_starts_it_anew(w, github):
    """The agent takes the conflict away while it still works, and waits again: the old end is no news."""
    turn = w.turn(w.owner)
    client = w.login(turn)
    _watch(client)
    github.page(mergeable_state="dirty")
    _tick(13, still_at_work=True)
    assert PullRequestWatch.objects.get().outcome == "conflict"
    github.page()
    assert _watch(client)["watching"] is True
    _tick(14)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().outcome == ""


def test_an_end_kept_when_it_is_set_again_as_the_clock_ticks_is_not_told(w, github, monkeypatch):
    turn, client = _merged_while_at_work(w, github)
    end = pr_watches._end

    def late(watch_id, how, *, now):
        monkeypatch.setattr(pr_watches, "_end", end)
        github.events()
        _watch(client)
        return end(watch_id, how, now=now)
    monkeypatch.setattr(pr_watches, "_end", late)
    _tick(6, still_at_work=True)
    _tick(7)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().outcome == ""


@pytest.mark.parametrize("ahead", ["a person's message", "the move to another machine"])
def test_what_runs_first_in_the_conversation_may_see_it_too(w, github, ahead):
    turn = w.turn(w.owner)
    _watch(w.login(turn))
    _done(turn)
    if ahead == "a person's message":
        first = w.turn(w.owner, chat=turn.chat_session)
        Turn.objects.filter(pk=first.pk).update(status=Turn.QUEUED, claimed_by=None)
    else:
        move = SessionHandoff.objects.create(session=turn.chat_session, deadline=timezone.now())
    github.events(("merged", timezone.now()))
    _tick(5)
    assert _wakes(turn) == []
    if ahead == "a person's message":
        Turn.objects.filter(pk=first.pk).update(status=Turn.RUNNING, claimed_by=w.box)
        assert _post(w.login(first), "seen", until="merged") is True
        _tick(6)
        assert _wakes(turn) == []
    else:
        SessionHandoff.objects.filter(pk=move.pk).update(settled_at=timezone.now(), quiet=True, parked_at=timezone.now())
        _tick(6)                        # parked: nothing but a message brings it back
        assert len(_wakes(turn)) == 1


@pytest.mark.parametrize("dispatched, by, told", [
    (False, "owner", 1), (False, "editor", 1), (False, "nobody", 0),
    (True, "owner", 1), (True, "editor", 0), (True, "nobody", 0)])
def test_a_turn_that_takes_messages_as_it_runs_is_told_at_once(w, github, dispatched, by, told):
    """Exactly when the claim would let the message into that turn (`routing.may_ride`), not a rule of its own."""
    Runner.objects.filter(pk=w.box.pk).update(capabilities={"midturn": 1})
    turn = w.turn(None if by == "nobody" else getattr(w, by))
    _watch(w.login(turn))
    if by == "nobody":                  # its box left a dialog open there
        RunnerBinding.objects.create(session=turn.chat_session, runner=w.box, session_key="k",
                                     pending_question={"options": [{"label": "Yes"}]})
    if dispatched:
        Turn.objects.filter(pk=turn.pk).update(agent=w.hal, chat_session=None, canopy_session=turn.chat_session)
    github.events(("merged", timezone.now()))
    _tick(5, still_at_work=True)
    wakes = _wakes(turn)
    assert len(wakes) == told and all(routing.blocking_turn(t) is None for t in wakes)


@pytest.mark.parametrize("ahead", ["a message nobody can take", "a move that never ends"])
def test_what_is_only_queued_there_holds_a_wait_for_minutes(w, github, ahead):
    """It may never run: a message pinned to a machine that is off held the wait until its limit, a day later."""
    turn, _client = _merged_while_at_work(w, github)
    if ahead == "a message nobody can take":
        off = Runner.objects.create(name="off", kind=Runner.CLOUD, owner=w.owner, workspace=w.ws)
        stuck = w.turn(w.owner, chat=Session.objects.create(agent=w.hal, workspace=w.ws, created_by=w.owner))
        Turn.objects.filter(pk=stuck.pk).update(status=Turn.QUEUED, claimed_by=None, pinned_runner=off,
                                                chat_session=turn.chat_session)
    else:
        SessionHandoff.objects.create(session=turn.chat_session, deadline=timezone.now())
    _tick(9)
    assert _wakes(turn) == []
    _tick(11)
    assert "is merged" in _wakes(turn)[0].prompt


def test_a_turn_that_outlasts_the_waits_limit_still_takes_it_back(w, github):
    turn, client = _merged_while_at_work(w, github)             # the limit is six hours
    _tick(6 * 60 + 31, still_at_work=True)
    assert _wakes(turn) == [] and _post(client, "seen", until="merged") is True
    _tick(6 * 60 + 32)
    assert _wakes(turn) == []


def test_a_wake_that_fails_after_such_a_turn_is_tried_again(w, github, monkeypatch):
    turn, _client = _merged_while_at_work(w, github)
    send = pr_watches._send
    monkeypatch.setattr(pr_watches, "_send", lambda *a: 1 / 0)
    _tick(8 * 60)
    assert PullRequestWatch.objects.get().ended_at is None
    monkeypatch.setattr(pr_watches, "_send", send)
    _tick(8 * 60 + 1)
    assert len(_wakes(turn)) == 1


def test_a_conversation_where_one_turn_follows_the_other_is_told_all_the_same(w, github):
    turn, _client = _merged_while_at_work(w, github)
    _done(turn)
    w.turn(w.owner, chat=turn.chat_session, claimed_at=timezone.now() + dt.timedelta(hours=5))
    _tick(6 * 60 + 29, still_at_work=True)
    assert _wakes(turn) == []
    _tick(6 * 60 + 31, still_at_work=True)
    assert "is merged" in _wakes(turn)[0].prompt


@pytest.mark.parametrize("at_work", [True, False])
def test_waits_that_end_close_together_come_as_one_message(w, github, at_work):
    turn = w.turn(w.owner)
    client = w.login(turn)
    github.page(8)
    _watch(client)
    _watch(client, number=8)
    _wake_in(client, 10)
    github.events(("merged", timezone.now()))
    _tick(5, still_at_work=at_work)
    github.events(("merged", timezone.now()), ("closed", timezone.now(), 8))
    _tick(9, still_at_work=at_work)
    _tick(11)
    [woken] = _wakes(turn)
    assert woken.prompt.count("Automatic message from canopy") == 1
    for words in (f"{LINK} is merged", "pull/8 was closed without", "canopy wait pr 8", "time you set here has come"):
        assert words in woken.prompt
    assert Message.objects.get(source_turn_id=woken.pk).plaintext == woken.prompt
    assert {(x.woke_id, x.ended_at is None) for x in PullRequestWatch.objects.all()} == {(woken.pk, False)}


def test_one_of_several_taken_back_leaves_the_others(w, github):
    turn = w.turn(w.owner)
    client = w.login(turn)
    github.page(8)
    _watch(client)
    _watch(client, number=8)
    github.events(("merged", timezone.now()), ("merged", timezone.now(), 8))
    _tick(5, still_at_work=True)
    assert _post(client, "stop") is True
    _tick(6)
    [woken] = _wakes(turn)
    assert "pull/8 is merged" in woken.prompt and "pull/7" not in woken.prompt


def test_a_message_a_machine_has_taken_is_not_added_to(w, github, monkeypatch):
    turn = w.turn(w.owner)
    client = w.login(turn)
    github.page(8)
    _watch(client)
    _watch(client, number=8)
    github.events(("merged", timezone.now()))
    _tick(5)
    [first] = _wakes(turn)
    unread = pr_watches._unread

    def taken_since(*a):
        found = unread(*a)
        Turn.objects.filter(pk=first.pk).update(status=Turn.RUNNING, claimed_by=w.box)
        return found
    monkeypatch.setattr(pr_watches, "_unread", taken_since)
    github.events(("merged", timezone.now(), 8))
    _tick(9)                            # taken between the look and the write: still told, on its own
    monkeypatch.setattr(pr_watches, "_unread", unread)
    _tick(13)
    first.refresh_from_db()
    assert "pull/8" not in first.prompt
    assert ["pull/8" in t.prompt for t in _wakes(turn) if t.pk != first.pk] == [True]


def test_a_message_its_machine_may_yet_say_it_delivered_is_not_added_to(w, github):
    """Queued again because the machine never reported it: the report can still come, and ends that message as read."""
    turn = w.turn(w.owner)
    client = w.login(turn)
    github.page(8)
    _watch(client)
    _watch(client, number=8)
    github.events(("merged", timezone.now()))
    _tick(5)
    [first] = _wakes(turn)
    Turn.objects.filter(pk=first.pk).update(origin_ref={**first.origin_ref, riders.UNREPORTED: {"rode": str(turn.pk)}})
    github.events(("merged", timezone.now(), 8))
    _tick(9)
    _tick(15)
    first.refresh_from_db()
    assert "pull/8" not in first.prompt
    assert ["pull/8" in t.prompt for t in _wakes(turn) if t.pk != first.pk] == [True]


def test_what_another_persons_turn_read_leaves_the_wait_of_the_first(w, github):
    chat = Session.objects.create(agent=w.hal, workspace=w.ws, title="Ship it", created_by=w.owner)
    SessionParticipant.objects.create(session=chat, user=w.editor, role=SessionParticipant.EDITOR)
    turn = w.turn(w.owner, chat=chat)
    _watch(w.login(turn))
    _done(turn)
    theirs = w.login(w.turn(w.editor, chat=chat))
    github.events(("merged", timezone.now()))
    _tick(5, still_at_work=True)
    assert _post(theirs, "seen", until="merged") is False
    _tick(6)
    assert [t.initiator_user for t in _wakes(turn)] == [w.owner]


def test_waits_for_different_people_are_told_apart(w, github):
    """Each message's turn has its own person's authority."""
    chat = Session.objects.create(agent=w.hal, workspace=w.ws, title="Ship it", created_by=w.owner)
    SessionParticipant.objects.create(session=chat, user=w.editor, role=SessionParticipant.EDITOR)
    github.page(8)
    turn = w.turn(w.owner, chat=chat)
    _watch(w.login(turn))
    _done(turn)
    _watch(w.login(w.turn(w.editor, chat=chat)), number=8)
    github.events(("merged", timezone.now()), ("merged", timezone.now(), 8))
    _tick(5)
    [first] = _wakes(turn)
    _done(first)
    _tick(6)
    told = {t.initiator_user: t.prompt for t in _wakes(turn)}
    assert "pull/7" in told[w.owner] and "pull/8" in told[w.editor]
    assert "pull/8" not in told[w.owner] and "pull/7" not in told[w.editor]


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

    PullRequestWatch.objects.update(ended_at=None, outcome="")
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


# -- a plain time ------------------------------------------------------------------

WAKE_UP = "/api/canopy-sessions/wake-up"


def _wake_in(client, minutes, status=200):
    r = client.post(WAKE_UP, json.dumps({"minutes": minutes}), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json()


def test_a_time_starts_the_same_conversation_once_and_asks_github_nothing(w, github):
    turn = w.turn(w.editor)
    client = w.login(turn)
    _wake_in(client, 15)
    assert _wake_in(client, 30)["at"] and PullRequestWatch.objects.count() == 1      # set again: it moves
    _done(turn)
    assert _tick(20) == []
    _tick(31)
    _tick(60)
    [woken] = _wakes(turn)
    assert "the time you set here has come" in woken.prompt and "github.com" not in woken.prompt
    assert (woken.initiator_kind, woken.initiator_user) == ("system", w.editor)
    assert (PullRequestWatch.objects.get().outcome, github.asked) == ("time_up", [])


def test_a_second_time_says_which_one_it_replaced(w, github):
    """One reminder silently took the place of another, for something else."""
    client = w.login(w.turn(w.editor))
    first = _wake_in(client, 120)
    assert "took the place" not in first["note"]
    was = dt.datetime.fromisoformat(first["at"])
    assert f"took the place of the time set before, {was:%Y-%m-%d %H:%M} UTC" in _wake_in(client, 15)["note"]
    _wake_in(client, 0)
    assert "took the place" not in _wake_in(client, 15)["note"]      # taken back: nothing was replaced


def test_a_time_stands_beside_a_pull_request_and_is_taken_back_with_zero(w, github):
    turn = w.turn(w.editor)
    client = w.login(turn)
    _watch(client)
    _wake_in(client, 15)
    assert not Session.objects.filter(housekeeping.candidates_q(), pk=turn.chat_session_id).exists()
    assert _wake_in(client, 0)["at"] is None
    _done(turn)
    _tick(20)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get(ended_at=None).number == 7


@pytest.mark.parametrize("minutes", [1, 4])
def test_a_time_too_near_to_end_a_turn_for_is_refused(w, minutes):
    _wake_in(w.login(w.turn(w.editor)), minutes, status=422)


def test_no_conversation_keeps_itself_going_with_times(w, github):
    turn = w.turn(w.editor)
    PullRequestWatch.objects.bulk_create(PullRequestWatch(
        session=turn.chat_session, repo="", number=0, until="time", expires_at=timezone.now(), ended_at=timezone.now(),
        outcome="time_up") for _ in range(pr_watches.MAX_TIMES))
    assert "12 times in a day" in json.dumps(_wake_in(w.login(turn), 15, status=409))
    PullRequestWatch.objects.update(ended_at=timezone.now() - dt.timedelta(hours=25))
    _wake_in(w.login(turn), 15)


def test_a_time_is_set_by_whoever_could_set_a_schedule_and_only_from_the_agents_turn(w, github):
    _wake_in(w.login(w.turn(w.viewer)), 15, status=403)
    raw, _ = PersonalToken.create_for_user(user=w.owner, label="mine")
    _wake_in(bearer_client(raw), 15, status=403)
    turn = w.turn(w.editor)
    _wake_in(w.login(turn), 15)
    Session.objects.filter(pk=turn.chat_session_id).update(status=Session.ARCHIVED)
    _tick(16)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().outcome == "session_closed"


def test_a_time_moved_as_it_comes_due_is_not_told_early(w, github, monkeypatch):
    turn = w.turn(w.editor)
    client = w.login(turn)
    _wake_in(client, 5)
    end = pr_watches._end

    def late(watch_id, how, *, now):
        monkeypatch.setattr(pr_watches, "_end", end)
        _wake_in(client, 60)
        return end(watch_id, how, now=now)

    monkeypatch.setattr(pr_watches, "_end", late)
    _tick(6)
    assert _wakes(turn) == [] and PullRequestWatch.objects.get().ended_at is None


def test_what_is_said_of_a_time_is_not_said_of_a_pull_request(w, github):
    raw, _ = PersonalToken.create_for_user(user=w.owner, label="mine")
    assert "pull request" not in json.dumps(_wake_in(bearer_client(raw), 15, status=403))
    turn = w.turn(turn_mode="auto")
    _wake_in(w.login(turn), 15)
    _wake_in(w.login(turn), False, status=422)          # not a 0: nothing is taken back
    _done(turn)
    assert "or a time" in housekeeping._why_not(Session.objects.get(pk=turn.chat_session_id))


# -- a workflow run ----------------------------------------------------------------

RUN_URL, RUN_ID = "/api/canopy-sessions/workflow-run-watches", 52_373_950_319
RUN_PAGE = f"/repos/{REPO}/actions/runs/{RUN_ID}"


def _watch_run(client, status=200, url=RUN_URL, **kw):
    r = client.post(url, json.dumps({"repo": "Acme/site", "run_id": RUN_ID} | kw), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json()


@pytest.mark.parametrize("conclusion, outcome, says", [
    ("success", "run_passed", "is over, and it passed"), ("failure", "run_failed", "did not pass"),
    ("cancelled", "run_failed", "did not pass")])
def test_a_long_run_starts_the_conversation_again_when_it_is_over(w, github, conclusion, outcome, says):
    """An agent started a run of 106 minutes and ended its turn; nobody was told how it went."""
    github.pages[RUN_PAGE] = {"status": "in_progress", "conclusion": None}
    turn = w.turn(w.editor)
    said = _watch_run(w.login(turn), hours=3)
    assert said["watching"] is True and said["link"].endswith(f"/actions/runs/{RUN_ID}")
    assert not Session.objects.filter(housekeeping.candidates_q(), pk=turn.chat_session_id).exists()
    _done(turn)
    _tick(100)
    assert _wakes(turn) == []
    github.pages[RUN_PAGE] = {"status": "completed", "conclusion": conclusion}
    _tick(107)
    _tick(300)
    [woken] = _wakes(turn)
    assert said["link"] in woken.prompt and says in woken.prompt and f"canopy wait run {RUN_ID}" in woken.prompt
    assert (woken.initiator_kind, woken.initiator_user) == ("system", w.editor)
    assert PullRequestWatch.objects.get().outcome == outcome


def test_a_run_that_never_ends_wakes_when_the_time_is_up(w, github):
    github.pages[RUN_PAGE] = {"status": "queued", "conclusion": None}
    turn = w.turn(w.editor)
    _watch_run(w.login(turn), hours=1)
    _done(turn)
    _tick(61)
    [woken] = _wakes(turn)
    assert "time you gave the wait is up" in woken.prompt and "deploy" not in woken.prompt


def test_a_run_is_read_no_more_than_every_few_minutes(w, github):
    github.pages[RUN_PAGE] = {"status": "in_progress", "conclusion": None}
    _watch_run(w.login(w.turn(w.editor)))
    for minute in range(1, 60):
        _tick(minute)
    assert set(github.asked) == {RUN_PAGE} and len(github.asked) <= 11


def test_a_run_that_is_over_or_not_public_sets_no_wait(w, github):
    github.pages[RUN_PAGE] = {"status": "completed", "conclusion": "failure"}
    client = w.login(w.turn(w.editor))
    said = _watch_run(client)
    assert (said["watching"], said["outcome"]) == (False, "run_failed")
    del github.pages[RUN_PAGE]
    assert "canopy wait time" in json.dumps(_watch_run(client, status=422))
    _watch_run(client, status=422, repo="nothing")
    assert not PullRequestWatch.objects.exists()


def test_a_run_stands_beside_the_other_waits_and_is_taken_back_alone(w, github):
    github.pages[RUN_PAGE] = {"status": "in_progress", "conclusion": None}
    turn = w.turn(w.editor)
    client = w.login(turn)
    _watch(client)
    _wake_in(client, 15)
    _watch_run(client)
    _watch_run(client, hours=2)          # set again: the same one
    assert PullRequestWatch.objects.filter(ended_at=None).count() == 3
    assert _watch_run(client, url=f"{RUN_URL}/stop") == {"stopped": True}
    assert _watch_run(client, url=f"{RUN_URL}/stop") == {"stopped": False}
    assert set(PullRequestWatch.objects.filter(ended_at=None).values_list("until", flat=True)) == {"merged", "time"}


def test_a_run_is_waited_for_by_whoever_could_set_a_schedule_and_only_from_the_agents_turn(w, github):
    github.pages[RUN_PAGE] = {"status": "in_progress", "conclusion": None}
    _watch_run(w.login(w.turn(w.viewer)), status=403)
    raw, _ = PersonalToken.create_for_user(user=w.owner, label="mine")
    _watch_run(bearer_client(raw), status=403)
    assert github.asked == []


# -- work that began as an email -----------------------------------------------------------

MAIL = "1a2c32b76bdb2426"


def _mailed(w, by, *, linked=True, **kw):
    """`by`'s email, in a turn as its box runs it: its `chat_session` is the thread's anchor, which holds nothing."""
    anchor = session_sync.email_thread_session(w.hal, MAIL, "The site is down")
    turn = w.turn(by, chat=anchor, origin=Turn.ORIGIN_EMAIL, turn_mode="auto", initiator_via="email",
                  claimed_at=timezone.now(), origin_ref={"thread_id": MAIL, "subject": "The site is down"}, **kw)
    if linked:
        work = session_sync.record_session(w.hal, MAIL, runner=w.box, session_key="05c619da", turn=turn).session
        assert work.pk != anchor.pk
        at = work.messages.count()
        Message.objects.create(session=work, role=Message.USER, plaintext="mail", turn_index=at)
        Message.objects.create(session=work, role=Message.ASSISTANT, plaintext="I will tell you when it is live.",
                               turn_index=at + 1)
    turn.refresh_from_db()
    return turn


@pytest.mark.parametrize("wait", ["merge", "deploy", "time", "run"])
def test_a_wait_set_from_an_email_wakes_the_session_that_holds_its_messages(w, github, wait):
    turn = _mailed(w, w.owner)
    client = w.login(turn)
    if wait == "time":
        _wake_in(client, 15)
    elif wait == "run":
        github.pages[RUN_PAGE] = {"status": "in_progress", "conclusion": None}
        _watch_run(client)
        github.pages[RUN_PAGE] = {"status": "completed", "conclusion": "success"}
    else:
        _watch(client, **({"until": "deployed"} if wait == "deploy" else {}))
    work = turn.canopy_session
    assert not Session.objects.filter(housekeeping.candidates_q(), pk=work.pk).exists()   # it waits, so it stays open
    _done(turn)
    if wait in ("merge", "deploy"):
        github.page(state="closed", merged=wait == "deploy", merged_at=timezone.now().isoformat())
        github.deploys(_run(9, timezone.now() + dt.timedelta(minutes=1)))
        _tick(16)
    _tick(40)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == work.pk and work.messages.count() == 2
    assert woken.origin_ref["thread_key"] == MAIL           # the box resumes the conversation it kept for the thread
    assert (woken.initiator_user, MAIL in woken.prompt) == (w.owner, True)
    assert "reply on that thread" in woken.prompt


@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.RUNNING])
def test_a_second_mail_on_the_thread_may_see_the_end_of_the_wait_first(w, github, status):
    """Its turn is the thread's own record's, and works in the session that waits."""
    turn = _mailed(w, w.owner)
    _watch(w.login(turn))
    _done(turn)
    second = _mailed(w, w.owner, linked=False)
    Turn.objects.filter(pk=second.pk).update(status=status, **({"claimed_by": None} if status == Turn.QUEUED else {}))
    github.events(("merged", timezone.now()))
    _tick(5, still_at_work=True)
    assert not Turn.objects.filter(initiator_via=pr_watches.VIA).exists()
    Turn.objects.filter(pk=second.pk).update(status=Turn.RUNNING, claimed_by=w.box)
    session_sync.record_session(w.hal, MAIL, runner=w.box, session_key="05c619da", turn=second)
    assert _post(w.login(second), "seen", until="merged") is True
    _tick(6)
    assert not Turn.objects.filter(initiator_via=pr_watches.VIA).exists()


def test_the_next_wait_of_that_work_still_answers_by_email_until_the_person_writes_in_it(w, github):
    turn = _mailed(w, w.owner)
    _wake_in(w.login(turn), 15)
    _done(turn)
    _tick(16)
    woken = Turn.objects.get(initiator_via=pr_watches.VIA)
    Turn.objects.filter(pk=woken.pk).update(status=Turn.RUNNING, claimed_by=w.box)
    _wake_in(w.login(woken), 15)
    _done(woken)
    _tick(17)
    again = Turn.objects.filter(initiator_via=pr_watches.VIA).latest("created_at")
    assert again.pk != woken.pk and again.chat_session_id == turn.canopy_session_id and MAIL in again.prompt
    typed = w.turn(w.owner, chat=turn.canopy_session)
    _wake_in(w.login(typed), 15)
    _done(typed)
    _done(again)
    _tick(18)
    last = Turn.objects.filter(initiator_via=pr_watches.VIA).latest("created_at")
    assert last.pk != again.pk and MAIL not in last.prompt


def test_a_wait_set_before_canopy_knows_the_emails_session_is_asked_for_again(w, github):
    client = w.login(_mailed(w, w.owner, linked=False))
    assert "not known in canopy yet" in json.dumps(_watch(client, status=409))
    assert "not known in canopy yet" in json.dumps(_wake_in(client, 15, status=409))
    assert not PullRequestWatch.objects.exists()


def test_an_email_answered_after_a_wait_closes_as_one_answered_at_once_does(w, github):
    turn = _mailed(w, w.owner)
    _wake_in(w.login(turn), 15)
    _done(turn)
    _tick(16)
    woken, work = Turn.objects.get(initiator_via=pr_watches.VIA), turn.canopy_session
    Turn.objects.filter(pk=woken.pk).update(status=Turn.DONE, handback="finished", turn_mode="auto")
    Message.objects.create(session=work, role=Message.ASSISTANT, plaintext="It is live, and I told you.", turn_index=5)
    assert close_policy.judge_answered_mail(work)[0] == judging.INERT
    newer = _mailed(w, w.owner, linked=False)
    Turn.objects.filter(pk=newer.pk).update(status=Turn.QUEUED, claimed_by=None)
    assert "newer email" in close_policy.judge_answered_mail(work)[1]


def _reported(w, turn, by):
    """The turn a managed child's report starts: in the thread's anchor, which is what its parent is recorded as. Its box
    opens a session for it under the anchor's own id, so from here on the anchor is bound to a runner."""
    report = w.turn(None, chat=turn.chat_session, initiator_via="report_back", initiator_user=by)
    anchor = turn.chat_session
    bound = session_sync.record_session(w.hal, str(anchor.pk), runner=w.box, session_key="c-report", turn=report)
    assert bound.session_id == anchor.pk
    return report


def test_canopys_own_messages_do_not_hide_that_the_work_came_by_email(w, github):
    """An approval's outcome starts a turn in the work session; the wait that turn sets still answers on the thread."""
    turn = _mailed(w, w.owner)
    _done(turn)
    told = w.turn(None, chat=turn.canopy_session, initiator_via="approval_decided", initiator_user=w.owner)
    _wake_in(w.login(told), 15)
    _done(told)
    _tick(16)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == turn.canopy_session_id and MAIL in woken.prompt


@pytest.mark.parametrize("wait", ["merge", "time"])
def test_a_wait_set_when_a_child_reports_to_email_work_wakes_the_work_session(w, github, wait):
    turn = _mailed(w, w.owner)
    _done(turn)
    report = _reported(w, turn, w.owner)
    client = w.login(report)
    if wait == "time":
        _wake_in(client, 15)
    else:
        _watch(client)
        github.events(("merged", timezone.now()))
    _done(report)
    _tick(16)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == turn.canopy_session_id and MAIL in woken.prompt


def test_a_mail_after_a_childs_report_waits_for_its_session_to_be_known(w, github):
    turn = _mailed(w, w.owner)
    _done(turn)
    _done(_reported(w, turn, w.owner))
    newer = _mailed(w, w.owner, linked=False)
    assert "not known in canopy yet" in json.dumps(_wake_in(w.login(newer), 15, status=409))


def test_a_mail_worked_on_in_the_threads_own_record_waits_there(w, github):
    """A record its box bound to the mail thread itself is where the messages are: there is no other session to wait for."""
    turn = _mailed(w, w.owner, linked=False)
    anchor = turn.chat_session
    RunnerBinding.objects.create(session=anchor, runner=w.box, session_key="k", thread_key=MAIL)
    session_sync.record_session(w.hal, MAIL, runner=w.box, session_key="k", turn=turn)
    _wake_in(w.login(turn), 15)
    assert PullRequestWatch.objects.get().session_id == anchor.pk


def test_that_wait_stays_where_it_was_when_its_person_only_reads_the_work_session(w, github):
    turn = _mailed(w, w.editor)
    _done(turn)
    report = _reported(w, turn, w.editor)
    client = w.login(report)
    _wake_in(client, 15)
    assert PullRequestWatch.objects.get().session_id == turn.chat_session_id
    _wake_in(client, 0)                                 # taken back from where it was set
    assert not PullRequestWatch.objects.filter(ended_at=None).exists()
    _wake_in(client, 15)
    _done(report)
    _tick(16)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == turn.chat_session_id and MAIL in woken.prompt


def _stopped(user):
    client = Client()
    client.force_login(user)
    listed = client.get("/api/me/attention/").json()
    return [i for group in listed.values() if isinstance(group, list) for i in group if i["kind"] == "wait_stopped"]


def test_a_person_is_told_that_the_work_they_mailed_was_closed_while_it_waited(w, github):
    turn = _mailed(w, w.owner)
    _watch(w.login(turn))
    _done(turn)
    assert _stopped(w.owner) == []
    control.close_session(session=turn.canopy_session)
    Session.objects.filter(pk=turn.canopy_session_id).update(status=Session.ARCHIVED)     # as its box reports it
    _tick(1)
    assert not Turn.objects.filter(initiator_via=pr_watches.VIA).exists()                   # closed is closed
    [row] = _stopped(w.owner)
    assert "/pull/7" in row["body"] and "Reply on that email" in row["body"] and not plain.jargon(row["body"])
    assert _stopped(w.editor) == []
    assert Event.objects.filter(kind="pr_watch.not_woken").count() == 1
    Session.objects.filter(pk=turn.canopy_session_id).update(status=Session.ACTIVE)
    assert _stopped(w.owner) == []


def test_a_chat_closed_while_it_waited_puts_nothing_on_anybodys_list(w, github):
    turn = w.turn(w.owner)
    _wake_in(w.login(turn), 15)
    Session.objects.filter(pk=turn.chat_session_id).update(status=Session.ARCHIVED)
    _tick(1)
    assert PullRequestWatch.objects.get().outcome == "session_closed" and _stopped(w.owner) == []
    assert not Event.objects.filter(kind="pr_watch.not_woken").exists()


@pytest.mark.parametrize("wait", ["merge", "time"])
def test_a_mail_after_its_works_words_were_deleted_may_still_wait(w, github, wait):
    """canopy links nothing to a conversation whose words its person deleted, so there is no session to ask again for."""
    turn = _mailed(w, w.owner)
    _done(turn)
    Session.objects.filter(pk=turn.canopy_session_id).update(content_deleted_at=timezone.now())
    newer = _mailed(w, w.owner, linked=False)
    session_sync.record_session(w.hal, MAIL, runner=w.box, session_key="05c619da", turn=newer)
    newer.refresh_from_db()
    assert newer.canopy_session_id is None
    client = w.login(newer)
    if wait == "time":
        _wake_in(client, 15)
    else:
        _watch(client)
        github.events(("merged", timezone.now()))
    _done(newer)
    _tick(16)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == newer.chat_session_id and MAIL in woken.prompt


def test_a_mail_whose_work_session_is_somebody_elses_waits_on_the_thread_itself(w, github):
    turn = _mailed(w, w.editor)
    Session.objects.filter(pk=turn.canopy_session_id).update(created_by=w.owner)
    client = w.login(turn)
    _wake_in(client, 15)
    _watch(client)
    assert {x.session_id for x in PullRequestWatch.objects.filter(ended_at=None)} == {turn.chat_session_id}
    _wake_in(client, 0)
    assert PullRequestWatch.objects.get(ended_at=None).number == 7        # taken back from where it was set
    _done(turn)
    github.events(("merged", timezone.now()))
    _tick(16)
    [woken] = Turn.objects.filter(initiator_via=pr_watches.VIA)
    assert woken.chat_session_id == turn.chat_session_id and MAIL in woken.prompt


def _mail_thread(turn):
    return caller_context.build(Turn.objects.get(pk=turn.pk))["conversation"]["mail_thread"]


def test_a_turn_is_told_which_mail_thread_its_work_answers_on(w, github):
    """canopy's end-of-turn check reads it: also in the turns canopy starts itself, whose own mail thread is null."""
    turn = _mailed(w, w.owner)
    assert _mail_thread(turn) == MAIL
    _wake_in(w.login(turn), 15)
    _done(turn)
    _tick(16)
    woken = Turn.objects.get(initiator_via=pr_watches.VIA)
    assert caller_context.build(woken)["conversation"]["thread_id"] is None and _mail_thread(woken) == MAIL
    _done(woken)
    told = w.turn(None, chat=turn.canopy_session, initiator_via="approval_decided", initiator_user=w.owner)
    assert _mail_thread(told) == MAIL
    _done(told)
    typed = w.turn(w.owner, chat=turn.canopy_session)       # the person is in the session now
    assert _mail_thread(typed) is None


def test_mail_that_only_set_off_a_trigger_waits_for_no_answer(w, github):
    """An alarm's mail starts the agent's own work: nobody is on that thread to be told."""
    anchor = session_sync.email_thread_session(w.hal, MAIL, "ALARM")
    alarm = w.turn(None, chat=anchor, origin=Turn.ORIGIN_EMAIL, initiator_via="agent_trigger:4", initiator_user=w.owner,
                   origin_ref={"thread_id": MAIL, "subject": "ALARM"})
    assert alarm.initiator_kind == "system" and _mail_thread(alarm) is None
    assert _mail_thread(w.turn(w.owner)) is None
