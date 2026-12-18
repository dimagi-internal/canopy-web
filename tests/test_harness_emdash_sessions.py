"""The emdash session controller — reported sessions + the list the phone reads."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


def _user(name):
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw")


def _ws(slug, owner, parent=None):
    ws = Workspace.objects.create(slug=slug, display_name=slug.title(), created_by=owner,
                                  parent=parent)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    return ws


def _runner(runner_owner, ws):
    return Runner.objects.create(
        name="jj-mbp", kind=Runner.EMDASH, host="jj-mac", owner=runner_owner, workspace=ws,
        status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
    )


def _report(client, runner_id, sessions):
    return client.post(
        f"/api/harness/runners/{runner_id}/sessions",
        {"sessions": sessions},
        content_type="application/json",
    )


def test_report_is_wholesale_and_upserts_a_binding_for_continue():
    from django.test import Client

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    c = Client()
    c.force_login(jj)

    r1 = _report(c, runner.id, [
        {"emdash_task": "cloud-runner", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-07-16T15:52:00Z"},
        {"emdash_task": "ddd", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-07-16T12:41:00Z"},
    ])
    assert r1.status_code == 200, r1.content
    assert RunnerBinding.objects.filter(runner=runner).count() == 2
    binding = RunnerBinding.objects.get(runner=runner, session_key="cloud-runner")
    assert binding.session.origin == Session.ORIGIN_RUNNER
    # The RunnerBinding IS the continue substrate now (SessionLink fold, Plan 3
    # Task 2): this SAME row carries thread_key="emdash:<task>" + host, so a
    # phone-dispatched Continue resolves onto it directly — no second row.
    assert binding.thread_key == "emdash:cloud-runner"
    assert binding.host == runner.host

    # A re-report with one session gone stops its liveness clock (durable, not deleted,
    # and it still knows its runner).
    r2 = _report(c, runner.id, [
        {"emdash_task": "cloud-runner", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-07-16T15:59:00Z"},
    ])
    assert r2.status_code == 200
    still_reported = RunnerBinding.objects.get(runner=runner, session_key="cloud-runner")
    dropped = RunnerBinding.objects.get(session_key="ddd")
    # Both keep their runner: identity is durable. Only the liveness CLOCK diverges —
    # the re-reported one is bumped, the dropped one is frozen and will age out of
    # `state=active` once it passes SESSION_LIVE_WINDOW.
    assert dropped.runner_id == runner.id
    assert dropped.live_seen_at < still_reported.live_seen_at
    assert Session.objects.filter(runner_binding=dropped).exists()


def test_report_dedupes_duplicate_task_names_keeping_newest():
    """emdash task names are NOT unique — a report can carry two open sessions that
    share a name. The report must dedupe, keeping the newest (the runner sends
    newest-first, so the first occurrence wins) — regression: two "mobile" tasks
    stranded the whole list."""
    from django.test import Client

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    c = Client()
    c.force_login(jj)

    resp = _report(c, runner.id, [
        {"emdash_task": "mobile", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-07-20T20:20:00Z"},
        {"emdash_task": "mobile", "project": "canopy-web", "status": "done",
         "last_interacted_at": "2026-07-17T15:48:00Z"},
    ])
    assert resp.status_code == 200, resp.content
    rows = RunnerBinding.objects.filter(runner=runner)
    assert rows.count() == 1
    kept = rows.get()
    assert kept.session_key == "mobile"
    assert kept.status == "in_progress"  # the newer (first) namesake won


def test_a_non_owner_cannot_report_for_another_users_runner():
    from django.test import Client

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    mallory = _user("mallory")
    _ws("mallory-space", mallory)
    c = Client()
    c.force_login(mallory)

    resp = _report(c, runner.id, [{"emdash_task": "x", "project": "canopy-web"}])
    assert resp.status_code == 404
    assert RunnerBinding.objects.filter(runner=runner).count() == 0


def _reported(task, **kw):
    from types import SimpleNamespace

    defaults = dict(project="canopy-web", status="in_progress", last_interacted_at=None,
                     recent_messages=[])
    defaults.update(kw)
    return SimpleNamespace(emdash_task=task, **defaults)


def test_list_is_tenant_scoped_and_hides_offline_runners():
    from datetime import timedelta
    from django.test import Client
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    live = _runner(jj, ws)
    replace_reported_sessions(live, ws, [_reported("cloud-runner")])

    # An offline runner's session is hidden (not deleted).
    stale = Runner.objects.create(
        name="old-mbp", kind=Runner.EMDASH, host="old", owner=jj, workspace=ws,
        status=Runner.ONLINE, last_heartbeat_at=timezone.now() - timedelta(hours=2),
    )
    replace_reported_sessions(stale, ws, [_reported("ghost")])

    c = Client()
    c.force_login(jj)
    rows = c.get("/api/harness/sessions").json()
    tasks = {r["emdash_task"] for r in rows}
    assert tasks == {"cloud-runner"}  # ghost hidden: its runner is not live

    # A non-member sees nothing.
    mallory = _user("mallory")
    _ws("mallory-space", mallory)
    mc = Client()
    mc.force_login(mallory)
    assert mc.get("/api/harness/sessions").json() == []


def test_list_no_longer_auto_joins_a_domain_matching_user_with_no_membership_row():
    """There is no auto-join (self-join replaces it).
    A @dimagi.com user who has never explicitly joined `dimagi` (via
    `POST /api/workspaces/dimagi/join`) has NO WorkspaceMembership row, and
    must see an EMPTY list — not the workspace's sessions — even though the
    workspace's `access_request_domains` would let them join. This rewrites what
    `test_list_auto_joins_a_domain_matching_user_with_no_membership_row` used
    to assert (that merely sharing the domain silently granted the list)."""
    from django.test import Client
    from apps.harness.session_sync import replace_reported_sessions

    owner = _user("owner")
    ws = _ws("dimagi", owner)
    ws.access_request_domains = ["dimagi.com"]
    ws.save(update_fields=["access_request_domains"])
    runner = _runner(owner, ws)
    replace_reported_sessions(runner, ws, [_reported("cloud-runner")])

    newcomer = _user("newcomer")  # newcomer@dimagi.com, no WorkspaceMembership row
    assert not WorkspaceMembership.objects.filter(user=newcomer).exists()

    c = Client()
    c.force_login(newcomer)
    rows = c.get("/api/harness/sessions").json()
    assert rows == []
    # Merely being domain-eligible must never have created a membership row
    # as a side effect of this GET.
    assert not WorkspaceMembership.objects.filter(user=newcomer).exists()


def test_list_is_newest_first_by_last_interacted_at():
    from datetime import timedelta
    from django.test import Client
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    replace_reported_sessions(runner, ws, [
        _reported("older", last_interacted_at=timezone.now() - timedelta(hours=1)),
        _reported("newer", last_interacted_at=timezone.now()),
    ])

    c = Client()
    c.force_login(jj)
    rows = c.get("/api/harness/sessions").json()
    tasks = [r["emdash_task"] for r in rows]
    assert tasks == ["newer", "older"]


def test_the_report_corrects_an_autotitled_session():
    """A session created on the phone is autotitled (first message, truncated)
    before any emdash task exists, so it would keep a sentence for a name while the
    sidebar showed the task. `record_session` only runs when a TURN is routed;
    the report path runs every ~10s, so the repair has to happen here too."""
    from django.test import Client

    from apps.canopy_sessions.models import Message, RunnerBinding, Session

    jj = _user("jj-title")
    ws = _ws("dimagi-title", jj)
    runner = _runner(jj, ws)
    title = "I think we basically implemented everything"
    session = Session.objects.create(workspace=ws, created_by=jj, title=title)
    Message.objects.create(session=session, turn_index=0, role=Message.USER,
                           plaintext=title, typed=True)
    RunnerBinding.objects.create(session=session, runner=runner,
                                 session_key="canopy-web-api-7716",
                                 thread_key="emdash:canopy-web-api-7716",
                                 host=runner.host)
    c = Client(); c.force_login(jj)
    _report(c, runner.id, [{"emdash_task": "canopy-web-api-7716", "project": "canopy-web"}])
    session.refresh_from_db()
    assert session.title == "canopy-web-api-7716"


def test_the_report_never_clobbers_a_title_a_human_chose():
    from django.test import Client

    from apps.canopy_sessions.models import RunnerBinding, Session

    jj = _user("jj-human")
    ws = _ws("dimagi-human", jj)
    runner = _runner(jj, ws)
    session = Session.objects.create(workspace=ws, created_by=jj, title="Ship the release")
    RunnerBinding.objects.create(session=session, runner=runner,
                                 session_key="canopy-web-api-7716",
                                 thread_key="emdash:canopy-web-api-7716",
                                 host=runner.host)
    c = Client(); c.force_login(jj)
    _report(c, runner.id, [{"emdash_task": "canopy-web-api-7716", "project": "canopy-web"}])
    session.refresh_from_db()
    assert session.title == "Ship the release"


def test_a_failing_retitle_never_breaks_the_session_report(monkeypatch):
    """The report is how canopy knows which sessions are alive. Shipping the
    retitle unguarded 500'd the WHOLE report on labs, so every session on that
    runner stopped being reported — a cosmetic nicety took out the liveness
    signal for the entire machine.

    Simulated by making the repair itself raise: the report must still succeed
    and still upsert the binding."""
    from django.test import Client

    from apps.canopy_sessions.models import RunnerBinding, Session
    from apps.harness import session_sync as hsvc

    jj = _user("jj-safe")
    ws = _ws("dimagi-safe", jj)
    runner = _runner(jj, ws)
    session = Session.objects.create(workspace=ws, created_by=jj, title="A sentence")
    RunnerBinding.objects.create(session=session, runner=runner,
                                 session_key="task-x",
                                 thread_key="emdash:task-x", host=runner.host)

    def boom(*a, **k):
        raise RuntimeError("retitle exploded")

    monkeypatch.setattr(hsvc, "_title_is_derived", boom)
    c = Client(); c.force_login(jj)
    resp = _report(c, runner.id, [{"emdash_task": "task-x", "project": "canopy-web"}])
    assert resp.status_code == 200, "a broken retitle must not fail the report"
    # And the liveness half still happened.
    binding = RunnerBinding.objects.get(session=session)
    assert binding.live_seen_at is not None


# NOT TESTED HERE, deliberately — and worth recording why.
#
# The production failure was:
#   TransactionManagementError: select_for_update cannot be used outside of a
#   transaction
# raised by POST /runners/{id}/sessions on labs, every ~10s, taking the liveness
# signal for a whole machine down with it.
#
# I wrote a test for it, then removed the fix to check the test actually caught
# the bug. It did not — it passed either way. pytest-django wraps each test in a
# transaction, and even `django_db(transaction=True)` did not reproduce the
# condition through the test client. A test that passes with the bug present is
# worse than no test: it claims coverage it does not have.
#
# The regression guard that DOES work is `test_a_failing_retitle_never_breaks_
# the_session_report` above: it asserts the report survives any failure in the
# cosmetic path, which is the property that actually matters here regardless of
# which exception is raised.


@pytest.mark.django_db
def test_a_menu_is_cleared_when_its_session_stops_being_reported():
    """A dialog is a claim about a screen. When emdash no longer has the task,
    that screen is gone and the claim has to go with it.

    `pending_question` is written only inside the loop over
    the sessions IN a report, so a session whose task had been deleted kept its
    last dialog forever — the API served a phone six buttons, every one of which
    could only fail, and the failure came back as "could not reach emdash on this
    runner", which was not even true. The runner cannot fix this from its side:
    it prunes its own copy, but it has no way to say anything about a session it
    can no longer see. Absence from the wholesale report is the observation.
    """
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)

    replace_reported_sessions(runner, ws, [_reported("gone-soon"), _reported("stays")])
    for key in ("gone-soon", "stays"):
        binding = RunnerBinding.objects.get(session_key=key)
        binding.pending_question = {"question": "pick one", "options": [{"number": 1, "label": "a"}]}
        binding.save()

    # "stays" is still reported AND still asking. Note the report is the fresh
    # observation for anything IN it (a reported session with no `question` is
    # correctly cleared by the loop above) — this clear is only for the sessions
    # the report can no longer say anything about at all.
    still_asking = _reported("stays")
    still_asking.question = {"question": "pick one", "options": [{"number": 1, "label": "a"}]}
    replace_reported_sessions(runner, ws, [still_asking])

    assert RunnerBinding.objects.get(session_key="gone-soon").pending_question is None
    # The one still open keeps its dialog — this must not become "clear them all".
    assert RunnerBinding.objects.get(session_key="stays").pending_question is not None


@pytest.mark.django_db
def test_clearing_a_stale_menu_does_not_touch_another_runners_sessions():
    """The report is wholesale PER RUNNER. Scoping the clear any wider would let
    one box's report retire dialogs on every other box."""
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    mine, theirs = _runner(jj, ws), _runner(jj, ws)

    replace_reported_sessions(theirs, ws, [_reported("elsewhere")])
    other = RunnerBinding.objects.get(session_key="elsewhere")
    other.pending_question = {"question": "still up", "options": []}
    other.save()

    replace_reported_sessions(mine, ws, [_reported("mine")])

    assert RunnerBinding.objects.get(session_key="elsewhere").pending_question is not None


@pytest.mark.django_db
def test_an_agent_session_tells_the_runner_which_emdash_project_it_lives_under():
    """The runner resolves a transcript by (project, task). An agent chat leaves
    `Session.project` blank — its worktree lives under the AGENT's repo — so
    shipping a bare `project` sent "" and the runner's `resolve_transcript`
    returned None. Both consumers then `continue`d, silently and forever: agent
    chats were never streamed and never backfilled.

    A fresh hal session sat at zero durable rows
    through a 7-minute backfill wait, so "load full session" could not work for
    any agent chat on the fleet.
    """
    from django.test import Client as DjangoClient

    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    replace_reported_sessions(runner, ws, [_reported("hal-chat-1")])

    binding = RunnerBinding.objects.get(session_key="hal-chat-1")
    session = binding.session
    from apps.agents.models import Agent

    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    session.project = ""            # an agent chat, not a repo chat
    session.agent = hal
    session.save(update_fields=["project", "agent"])
    binding.backfill_requested = True
    binding.save(update_fields=["backfill_requested"])

    assert session.emdash_project == "hal"

    client = DjangoClient()
    client.force_login(jj)
    for path, key in ((f"/api/harness/runners/{runner.id}/backfills", "backfills"),
                      (f"/api/harness/runners/{runner.id}/streams", "streams")):
        rows = client.get(path).json()[key]
        mine = [r for r in rows if r["session_key"] == "hal-chat-1"]
        assert mine, f"{key} did not list the session at all"
        assert mine[0]["project"] == "hal", (
            f"{key} sent project={mine[0]['project']!r}; the runner cannot resolve "
            f"a transcript without it")


@pytest.mark.django_db
def test_a_repo_chat_still_reports_its_own_project():
    """The fallback must not swallow the case it is falling back FROM."""
    from apps.canopy_sessions.models import Session

    assert Session(project="canopy-web").emdash_project == "canopy-web"
    assert Session(project="").emdash_project == ""


@pytest.mark.django_db
def test_an_answer_survives_the_control_channel_being_down():
    """The WS frame is the doorbell; the record is what makes the tap survive.

    A frame published while the runner's control channel is down lands in a
    Channels group with no consumer and is discarded — and because the runner
    keeps heartbeating over REST it reads ONLINE the whole time, so the API
    answers `ok:true` and NOTHING records the loss: an answer sent between
    control-channel reconnects never reaches the runner at all (no keystroke, no
    refusal, no log line).
    That is the purest form of "clicking does nothing".
    """
    from django.test import Client as DjangoClient

    from apps.canopy_sessions import control as chat_control
    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    replace_reported_sessions(runner, ws, [_reported("chat-1")])
    binding = RunnerBinding.objects.get(session_key="chat-1")

    assert chat_control.answer_menu(session=binding.session, option=2) == "sent"

    client = DjangoClient()
    client.force_login(jj)
    answers = client.get(f"/api/harness/runners/{runner.id}/menu-answers").json()["answers"]
    assert [(a["session_key"], a["option"]) for a in answers] == [("chat-1", 2)], (
        "an answer that only ever existed as a WS frame is one the runner can "
        "never recover")
    # Task names are unique per emdash PROJECT only (ada's and eva's "editing"):
    # the runner aims the keystroke by (project, task).
    assert answers[0]["project"] == binding.session.emdash_project != ""
    answer_id = answers[0]["answer_id"]

    ok = client.post(f"/api/harness/runners/{runner.id}/menu-answer-result",
                     data={"session_id": str(binding.session_id),
                           "answer_id": answer_id, "outcome": "answered"},
                     content_type="application/json").json()
    assert ok["ok"] is True
    assert client.get(f"/api/harness/runners/{runner.id}/menu-answers").json()["answers"] == []


@pytest.mark.django_db
def test_a_stale_result_never_retires_a_newer_answer():
    """Pressing an answer twice means a SECOND keystroke into a session that has
    moved on, so results are matched on id rather than on session."""
    from django.test import Client as DjangoClient

    from apps.canopy_sessions import control as chat_control
    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    replace_reported_sessions(runner, ws, [_reported("chat-1")])
    binding = RunnerBinding.objects.get(session_key="chat-1")

    chat_control.answer_menu(session=binding.session, option=1)
    binding.refresh_from_db()
    stale_id = binding.pending_answer["id"]
    chat_control.answer_menu(session=binding.session, option=2)   # they tapped again

    client = DjangoClient()
    client.force_login(jj)
    out = client.post(f"/api/harness/runners/{runner.id}/menu-answer-result",
                      data={"session_id": str(binding.session_id),
                            "answer_id": stale_id, "outcome": "answered"},
                      content_type="application/json").json()
    assert out["ok"] is False
    binding.refresh_from_db()
    assert binding.pending_answer["option"] == 2, "the newer tap was thrown away"


@pytest.mark.django_db
def test_a_close_survives_the_control_channel_being_down():
    """The twin of the menu-answer case, for the other verb that only ever
    existed as a WS frame.

    A real close returned `{"ok":true,"closing":true}`
    and the runner logged nothing at all — no attempt, no error — so the emdash
    task stayed open and the session stayed active. `/close`'s own fallback ("the
    task's plain absence from the following report retires it anyway") assumes
    the runner DELETED the task, which never happens if the frame is lost.
    """
    from django.test import Client as DjangoClient

    from apps.canopy_sessions import control as chat_control
    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.session_sync import replace_reported_sessions

    jj = _user("jj")
    ws = _ws("dimagi", jj)
    runner = _runner(jj, ws)
    replace_reported_sessions(runner, ws, [_reported("chat-1")])
    binding = RunnerBinding.objects.get(session_key="chat-1")
    binding.reported_at = binding.live_seen_at        # a runner is holding a task
    binding.save(update_fields=["reported_at"])

    assert chat_control.close_session(session=binding.session) == "closing"

    client = DjangoClient()
    client.force_login(jj)
    closes = client.get(f"/api/harness/runners/{runner.id}/closes").json()["closes"]
    assert [c["session_key"] for c in closes] == ["chat-1"], (
        "a close that only ever existed as a WS frame is one the runner can "
        "never recover")
    # The runner REFUSES a delete it cannot place in one project, so the project
    # must ride along — by name alone it could delete another agent's session.
    assert closes[0]["project"] == binding.session.emdash_project != ""

    # The task going away IS the close being satisfied — the wholesale report
    # already decides what is open, so nothing else needs to ack it.
    replace_reported_sessions(runner, ws, [])
    assert client.get(f"/api/harness/runners/{runner.id}/closes").json()["closes"] == []


def test_a_reported_session_belongs_to_the_agent_its_project_names():
    """A runner is a MACHINE serving several agents across tenants, so its own
    workspace cannot answer "whose work is this".

    The wholesale sweep carries no agent, so canopy would file every reported session
    under the runner's workspace with `agent = NULL`. When all three runners are
    registered in `dimagi` while ace, ada, echo and hal live in `connect`, each of
    those agents' sessions would sit in a
    tenant that does not contain the agent it is about, readable by that
    tenant's members and invisible to any lister scoped to the agent's own. The
    feed's `agent: null` is the same defect seen from the other side.
    """
    from django.test import Client

    from apps.agents.models import Agent

    jj = _user("jj")
    runner_ws = _ws("dimagi", jj)          # where every runner is registered
    # Where the agents actually live: a division of the runner's tree, which is
    # what puts them in the runner's tenant (a slug in ANOTHER tree is not theirs).
    agent_ws = _ws("connect", jj, parent=runner_ws)
    ace = Agent.objects.create(slug="ace", name="ACE", workspace=agent_ws)
    runner = _runner(jj, runner_ws)
    c = Client()
    c.force_login(jj)

    assert _report(c, runner.id, [
        {"emdash_task": "ace-kmc-metrics", "project": "ace", "status": "in_progress",
         "last_interacted_at": "2026-09-08T05:17:00Z"},
        # A real repo checkout that is nobody's agent stays with the runner —
        # the rule is "the project NAMES an agent", not "everything moves".
        {"emdash_task": "ddd", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-09-08T05:10:00Z"},
    ]).status_code == 200

    mine = RunnerBinding.objects.get(runner=runner, session_key="ace-kmc-metrics").session
    assert mine.agent_id == ace.id, "the project named an agent; the session is that agent's"
    assert mine.workspace_id == agent_ws.pk, "tenant follows the agent, not the machine"
    # XOR (chat_session_not_agent_and_project) — and nothing is lost, because
    # `emdash_project` answers with the agent's slug instead. That value is what
    # the runner resolves a transcript by, and what RunnerBinding caches.
    assert mine.project == ""
    assert mine.emdash_project == "ace"

    theirs = RunnerBinding.objects.get(runner=runner, session_key="ddd").session
    assert theirs.agent_id is None
    assert theirs.workspace_id == runner_ws.pk
    assert theirs.project == "canopy-web"


def test_the_reuse_key_the_report_loop_uses_does_not_move():
    """The 10-second report loop reuses on RunnerBinding.emdash_project, which is
    a CACHE of session.emdash_project — identical whether the project sits on the
    session or is derived from its agent. If re-homing moved that key, every
    report would fail to find its own binding and fork a duplicate session on a
    ten-second cadence, which is why it is asserted rather than assumed."""
    from django.test import Client

    from apps.agents.models import Agent

    jj = _user("jj")
    runner_ws = _ws("dimagi", jj)
    agent_ws = _ws("connect", jj)
    agent_ws.parent = runner_ws  # one organisation, as in prod: a flat feed spans one tree
    agent_ws.save()
    Agent.objects.create(slug="ace", name="ACE", workspace=agent_ws)
    runner = _runner(jj, runner_ws)
    c = Client()
    c.force_login(jj)

    payload = [{"emdash_task": "ace-kmc-metrics", "project": "ace",
                "status": "in_progress", "last_interacted_at": "2026-09-08T05:17:00Z"}]
    assert _report(c, runner.id, payload).status_code == 200
    first = RunnerBinding.objects.get(runner=runner, session_key="ace-kmc-metrics")

    # Report the same task again, as the runner does every ~10s.
    assert _report(c, runner.id, payload).status_code == 200
    assert RunnerBinding.objects.filter(session_key="ace-kmc-metrics").count() == 1
    again = RunnerBinding.objects.get(runner=runner, session_key="ace-kmc-metrics")
    assert again.pk == first.pk, "the second report forked a new binding"
    assert again.session_id == first.session_id, "the second report forked a new session"
    assert again.emdash_project == "ace"


def test_the_feed_names_the_agent_and_keeps_project_meaningful():
    """The feed is what a consumer builds "find the active ACE runs" on, so it
    has to say WHOSE run each one is.

    Without an `agent` field every consumer reads the row as
    `agent: null` — indistinguishable from "known to belong to nobody". The only
    signal is `project`, and once these rows are attributed to their agent the
    XOR constraint necessarily clears that column, so a field reading it
    directly would answer "" for every agent-owned run. `emdash_project` is the value that never moved.
    """
    from django.test import Client

    from apps.agents.models import Agent

    jj = _user("jj")
    runner_ws = _ws("dimagi", jj)
    agent_ws = _ws("connect", jj)
    agent_ws.parent = runner_ws  # one organisation, as in prod: a flat feed spans one tree
    agent_ws.save()
    Agent.objects.create(slug="ace", name="ACE", workspace=agent_ws)
    runner = _runner(jj, runner_ws)
    c = Client()
    c.force_login(jj)

    assert _report(c, runner.id, [
        {"emdash_task": "ace-kmc-metrics", "project": "ace", "status": "in_progress",
         "last_interacted_at": "2026-09-08T05:17:00Z"},
        {"emdash_task": "ddd", "project": "canopy-web", "status": "in_progress",
         "last_interacted_at": "2026-09-08T05:10:00Z"},
    ]).status_code == 200

    rows = {r["emdash_task"]: r for r in c.get("/api/harness/sessions").json()}

    mine = rows["ace-kmc-metrics"]
    assert mine["agent"] == "ace", "the feed must say whose run this is"
    assert mine["project"] == "ace", "project stays meaningful via emdash_project"

    # A repo checkout that is nobody's agent: null agent is the TRUE answer here,
    # and the project is its own.
    theirs = rows["ddd"]
    assert theirs["agent"] is None
    assert theirs["project"] == "canopy-web"


def _report_with_human_titles(n, tag):
    """`n` reported sessions, each titled by a person (not its task, not its opening)."""
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext

    from apps.canopy_sessions.models import Message

    jj = _user(f"jj-{tag}")
    ws = _ws(f"dimagi-{tag}", jj)
    runner = _runner(jj, ws)
    for i in range(n):
        session = Session.objects.create(workspace=ws, created_by=jj, title=f"Chosen name {i}")
        Message.objects.create(session=session, turn_index=0, role=Message.USER,
                               plaintext=f"opening words {i}", typed=True)
        RunnerBinding.objects.create(session=session, runner=runner, session_key=f"task-{i}",
                                     thread_key=f"emdash:task-{i}", host=runner.host)
    c = Client(); c.force_login(jj)
    def reported(at):  # a report that differs from the last runs in full (no replay)
        return [{"emdash_task": f"task-{i}", "project": "canopy-web",
                 "last_interacted_at": at} for i in range(n)]

    _report(c, runner.id, reported("2026-12-18T01:00:00Z"))  # settle; measure the next one
    with CaptureQueriesContext(connection) as ctx:
        assert _report(c, runner.id, reported("2026-12-18T01:00:10Z")).status_code == 200
    return [q["sql"] for q in ctx.captured_queries]


def test_the_retitle_check_reads_openings_once_per_report_not_per_session():
    """Every ~10s report re-asks, for each session a person named, whether its title was
    generated. That read is batched for the report and takes no savepoint per session."""
    few, many = _report_with_human_titles(2, "few"), _report_with_human_titles(8, "many")
    opening_reads = [len([q for q in sqls if "canopy_sessions_message" in q]) for sqls in (few, many)]
    assert opening_reads[0] == opening_reads[1], opening_reads
    savepoints = [len([q for q in sqls if q.upper().startswith("SAVEPOINT")]) for sqls in (few, many)]
    assert savepoints[0] == savepoints[1], savepoints
    assert all(s.title.startswith("Chosen name") for s in Session.objects.all())
