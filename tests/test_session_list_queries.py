"""The session list reads each row's working runner in one query for the page.

Every row asks whether its in-flight turn's runner is still reachable
(`session_state.turn_in_flight`). Asked row by row that is a runner read per
session, and `/api/me/sessions/` (up to 500 rows, once per organisation) is
canopy-web's most-called slow request; `session_state.prime_working_runners`
reads them once for the lot, with the same answer.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def world():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="a0", name="A0", workspace=ws, owner=jj)
    live = Runner.objects.create(name="live", kind=Runner.CLOUD, host="live", owner=jj, workspace=ws,
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    gone = Runner.objects.create(name="gone", kind=Runner.CLOUD, host="gone", owner=jj, workspace=ws,
                                 status=Runner.DISCONNECTED,
                                 last_heartbeat_at=timezone.now() - timezone.timedelta(days=2))
    return {"jj": jj, "ws": ws, "agent": agent, "live": live, "gone": gone}


def _session(world, i, runner):
    s = Session.objects.create(workspace=world["ws"], agent=world["agent"], created_by=world["jj"], title=f"s{i}")
    now = timezone.now()
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                        idempotency_key=uuid.uuid4().hex, status=Turn.CLAIMED, claimed_by=runner,
                        claimed_at=now, lease_expires_at=now + timezone.timedelta(minutes=5))
    return s


def _list(user, path="/api/me/sessions/"):
    c = Client()
    c.force_login(user)
    c.get(path)  # warm the session
    with CaptureQueriesContext(connection) as ctx:
        resp = c.get(path)
    assert resp.status_code == 200, resp.content
    return len(ctx.captured_queries), resp.json()


@pytest.mark.parametrize("path", ["/api/me/sessions/", "/api/canopy-sessions/search"])
def test_the_list_costs_the_same_for_three_sessions_or_twelve(world, path):
    for i in range(3):
        _session(world, i, world["live"] if i % 2 else world["gone"])
    few, _ = _list(world["jj"], path)
    for i in range(3, 12):
        _session(world, i, world["live"] if i % 2 else world["gone"])
    many, _ = _list(world["jj"], path)
    assert many == few, (few, many)


@pytest.mark.parametrize("path", ["/api/me/sessions/", "/api/canopy-sessions/search"])
def test_the_list_builds_the_callers_rule_once(world, path, monkeypatch):
    """Prod: `18xSELECT agents_agent[user_id]@canopy_sessions/access.py` per list — the rule
    (`visible_session_q`) rebuilt for every organisation and every row-marking pass, each
    build re-reading the caller's agents, coaching and learning-mode standing."""
    from apps.canopy_sessions import access

    for i in range(3):
        _session(world, i, world["live"])
    c = Client()
    c.force_login(world["jj"])
    c.get(path)  # warm the session
    built = []
    real = access._visible_session_q
    monkeypatch.setattr(access, "_visible_session_q", lambda user, **kw: built.append(kw) or real(user, **kw))
    assert c.get(path).status_code == 200
    assert len(built) == len({tuple(sorted(k.items())) for k in built}), built  # once per (caller, brain)


def test_outside_a_list_the_rule_is_built_per_call(world):
    """`read_once` holds the rule only for a read-only route that opens it; anything
    else (a write that changes what the caller may read) builds it fresh."""
    from apps.canopy_sessions import access

    assert access.visible_session_q(world["jj"]) is not access.visible_session_q(world["jj"])
    with access.read_once():
        assert access.visible_session_q(world["jj"]) is access.visible_session_q(world["jj"])


def test_running_is_read_from_the_runner_the_turn_is_on(world):
    on_live = _session(world, 1, world["live"])
    on_gone = _session(world, 2, world["gone"])
    _, rows = _list(world["jj"])
    running = {r["id"]: r["running"] for r in rows}
    assert running[str(on_live.pk)] is True
    assert running[str(on_gone.pk)] is False  # a turn on a box that stopped heartbeating is paused


def test_a_session_read_builds_each_answer_once(world):
    """GET /api/canopy-sessions/<id> asks the caller's read legs, the learning-reads switch
    and the session's audience from several places (role, window, audience, status): each
    is built once for the request. The built-in learner exists, as on any migrated database:
    without it the read stops before it asks which workspaces are on."""
    from apps.brain import registry
    from apps.brain.models import WorkspaceLearningReads

    registry.ensure_builtin()
    WorkspaceLearningReads.objects.create(workspace=world["ws"], on=True)
    s = _session(world, 0, world["live"])
    path = f"/api/canopy-sessions/{s.pk}"
    n, body = _list(world["jj"], path)
    assert body["id"] == str(s.pk)
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        assert c.get(path).status_code == 200
    sqls = [q["sql"] for q in ctx.captured_queries]
    switch = [q for q in sqls if 'FROM "brain_workspacelearningreads"' in q and '"on"' in q]
    # Two questions, each asked once: is any workspace on (`any_on`), and which are (`on_slugs`).
    assert len(switch) == len(set(switch)) == 2, switch
    assert sum('FROM "brain_learningconsent"' in q for q in sqls) <= 2


def test_a_session_matched_by_several_legs_is_listed_once_with_no_distinct(world):
    """The read rule is a semi-join (`access.readable_sessions`): a session the caller
    started AND is a participant of, with other participants too, is one row — and the
    list's query carries no DISTINCT over its annotated columns."""
    from apps.canopy_sessions.models import SessionParticipant

    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    WorkspaceMembership.objects.create(workspace=world["ws"], user=other, role=WorkspaceMembership.EDITOR)
    s = _session(world, 0, world["live"])
    SessionParticipant.objects.create(session=s, user=world["jj"])
    SessionParticipant.objects.create(session=s, user=other)
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        rows = c.get("/api/canopy-sessions/?state=all").json()
    assert [r["id"] for r in rows].count(str(s.pk)) == 1
    listing = [q["sql"] for q in ctx.captured_queries if 'FROM "canopy_sessions_session"' in q["sql"]
               and "_opening" in q["sql"]]
    assert listing and not any(q.lstrip().upper().startswith("SELECT DISTINCT") for q in listing)
    mine = c.get("/api/me/sessions/?state=all").json()
    assert [r["id"] for r in mine].count(str(s.pk)) == 1


def test_a_list_row_reads_no_column_the_list_leaves_behind(world, monkeypatch):
    """`session_row.slim_for_list` leaves the agent's persona and runtime config, the runner's health
    and its fleet's keys, a session's page state and (without `reply`) the binding's tail out of the
    list's read. A row that reads one would load it lazily, one query per session: this fails on that
    load. Agents and runners are read once for the page, so the cost stays flat as rows grow."""
    from django.db.models.query_utils import DeferredAttribute

    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.models import RunnerAccountList, RunnerFleet

    creds = RunnerAccountList.objects.create(name="s", workspace=world["ws"], owner=world["jj"])
    fleet = RunnerFleet.objects.create(name="dimagi-fleet-1", workspace=world["ws"], owner=world["jj"],
                                       region="us-east-1", group_name="g", account_list=creds,
                                       status=RunnerFleet.ACTIVE, vault_wraps={"k": "w" * 500})
    Runner.objects.filter(pk=world["live"].pk).update(fleet=fleet, instance_id="i-0ae8", health={"h": "x" * 500})
    Agent.objects.filter(pk=world["agent"].pk).update(persona="p" * 5000, runtime_sources={"k": "v"})
    for i in range(3):
        s = _session(world, i, world["live"])
        RunnerBinding.objects.create(session=s, runner=world["live"], session_key=f"k{i}", thread_key=f"t{i}",
                                     tail=[{"role": "user", "text": "q"}, {"role": "assistant", "text": f"a{i}"}])

    lazy = []
    real = DeferredAttribute.__get__

    def watch(self, instance, cls=None):
        if instance is not None and self.field.attname not in instance.__dict__:
            lazy.append(f"{type(instance).__name__}.{self.field.attname}")
        return real(self, instance, cls)

    monkeypatch.setattr(DeferredAttribute, "__get__", watch)
    for path in ("/api/me/sessions/", "/api/me/sessions/?reply=true", "/api/canopy-sessions/search"):
        few, body = _list(world["jj"], path)
        rows = body["sessions"] if isinstance(body, dict) else body
        assert {r["agent_slug"] for r in rows} == {"a0"}
        assert {r["runner_fleet"]["name"] for r in rows if r["runner_fleet"]} == {"dimagi-fleet-1"}
        if "reply" in path:  # the runner's tail is what the feed's reply reads
            assert {r["last_reply"] for r in rows if r["agent_spoke_last"]} <= {"a0", "a1", "a2"}
        assert not lazy, (path, lazy)
    many_before, _ = _list(world["jj"], "/api/me/sessions/")
    for i in range(3, 9):
        s = _session(world, i, world["gone"])
        RunnerBinding.objects.create(session=s, runner=world["gone"], session_key=f"k{i}", thread_key=f"t{i}")
    many, _ = _list(world["jj"], "/api/me/sessions/")
    assert many == many_before and not lazy, (many_before, many, lazy)


@pytest.mark.parametrize("path", ["/api/me/sessions/", "/api/me/sessions/?reply=true", "/api/canopy-sessions/search"])
def test_the_pages_write_and_move_checks_do_not_rebuild_the_read_rule(world, path, monkeypatch):
    """Prod: `SELECT canopy_sessions_session[id]@access.py:940<access.py:1173` (`readable_ids` under
    `movable_ids`) at 551ms, and again under `writable_ids` for each organisation. The page was
    already read through the rule (`access.mark_listed_readable`), so neither builds it again.
    The answers stay `may_move` / `can_write`'s, row by row."""
    from apps.canopy_sessions import access
    from apps.canopy_sessions.models import RunnerBinding
    from apps.harness.models import RunnerAdmin

    other = get_user_model().objects.create_user(username="o", email="o@dimagi.com")
    box = Runner.objects.create(name="box", kind=Runner.CLOUD, host="box", owner=other, workspace=world["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    RunnerAdmin.objects.create(runner=box, user=world["jj"])
    for i in range(4):
        s = Session.objects.create(workspace=world["ws"], agent=world["agent"], title=f"d{i}",
                                   origin=Session.ORIGIN_RUNNER, created_by=None if i % 2 else world["jj"])
        RunnerBinding.objects.create(session=s, runner=box, session_key=f"d{i}", thread_key=f"d{i}", host=box.host)
    c = Client()
    c.force_login(world["jj"])
    c.get(path)  # warm the session
    asked = []
    real = access.readable_ids
    monkeypatch.setattr(access, "readable_ids", lambda *a, **kw: asked.append(a) or real(*a, **kw))
    resp = c.get(path)
    assert resp.status_code == 200
    assert not asked, asked
    body = resp.json()
    rows = body["sessions"] if isinstance(body, dict) else body
    assert rows
    for r in rows:
        s = Session.objects.get(pk=r["id"])
        assert r["can_transfer"] == access.may_move(world["jj"], s), r["title"]


def test_the_page_marks_are_only_read_for_the_viewer_they_were_made_for(world):
    """A mark made for one person (`mark_listed_readable`) never answers for another."""
    from apps.canopy_sessions import access

    other = get_user_model().objects.create_user(username="o2", email="o2@dimagi.com")
    WorkspaceMembership.objects.create(workspace=world["ws"], user=other, role=WorkspaceMembership.EDITOR)
    s = _session(world, 0, world["live"])
    rows = access.mark_listed_readable(world["jj"], [s])
    assert access._readable_among(world["jj"], rows) == {s.pk}
    assert access._readable_among(other, rows) == access.readable_ids(other, [s.pk])


def test_the_list_reads_the_callers_guest_standing_once(world):
    """`wsvc.guest_scopes` is asked by every build of the read rule (`access._guest_app_q`): once
    per request, not once per build."""
    for i in range(3):
        _session(world, i, world["live"])
    _, _ = _list(world["jj"])
    c = Client()
    c.force_login(world["jj"])
    c.get("/api/me/sessions/?reply=true")
    with CaptureQueriesContext(connection) as ctx:
        assert c.get("/api/me/sessions/?reply=true").status_code == 200
    guest = [q for q in ctx.captured_queries
             if 'FROM "workspaces_workspacemembership"' in q["sql"] and "'guest'" in q["sql"]
             and '"scope"' in q["sql"]]
    assert len(guest) <= 1, len(guest)


@pytest.mark.parametrize("base", ["/api/me/sessions/", "/api/canopy-sessions/"])
def test_a_row_the_limit_cuts_is_never_built(world, base, monkeypatch):
    """Prod built and validated ~300 rows to send 200. The page is ranked first and clamped, and
    only what is sent goes through `session_out` — in the same order the whole list has."""
    from apps.canopy_sessions import api_read

    for i in range(6):
        _session(world, i, world["live"] if i % 2 else world["gone"])
    c = Client()
    c.force_login(world["jj"])
    whole = [r["id"] for r in c.get(base).json()]
    built = []
    real = api_read.session_out
    monkeypatch.setattr(api_read, "session_out", lambda s, **kw: built.append(s.pk) or real(s, **kw))
    for reply in ("", "&reply=true"):
        built.clear()
        rows = c.get(f"{base}?limit=2{reply}").json()
        assert [r["id"] for r in rows] == whole[:2]
        assert len(built) == 2, built
    assert [r["running"] for r in c.get(base).json()] == sorted(
        (r["running"] for r in c.get(base).json()), reverse=True)


def test_the_ranking_reads_open_turns_once_and_agrees_with_the_subqueries(world):
    """The list ranks every session it may show on whether a turn is open and which runner is
    working it. `session_state.prime_state` reads the open turns that drive them in one query
    (prod: three correlated turn subqueries per row were the list's slowest query); it answers
    as `with_state` does for every way a turn drives a session."""
    from apps.canopy_sessions import session_state
    from apps.canopy_sessions.models import RunnerBinding

    now = timezone.now()

    def turn(**kw):
        return Turn.objects.create(origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="p", idempotency_key=uuid.uuid4().hex,
                                   **kw)

    rows = [Session.objects.create(workspace=world["ws"], agent=world["agent"], created_by=world["jj"], title=f"p{i}")
            for i in range(6)]
    turn(chat_session=rows[0], status=Turn.QUEUED)
    turn(chat_session=rows[0], status=Turn.QUEUED)
    turn(chat_session=rows[1], status=Turn.CLAIMED, claimed_by=world["gone"], claimed_at=now - timezone.timedelta(minutes=5))
    turn(canopy_session=rows[1], agent=world["agent"], status=Turn.RUNNING, claimed_by=world["live"], claimed_at=now)
    turn(canopy_session=rows[2], agent=world["agent"], status=Turn.NEEDS_HUMAN)
    RunnerBinding.objects.create(session=rows[3], runner=world["live"], session_key="key-3")
    turn(agent=world["agent"], session_key="key-3", status=Turn.CLAIMED, claimed_by=world["live"], claimed_at=now)
    rider = turn(chat_session=rows[4], status=Turn.DONE)
    turn(chat_session=rows[4], status=Turn.RUNNING, claimed_by=world["gone"], claimed_at=now, rides_turn=rider)
    turn(chat_session=rows[5], status=Turn.DONE, claimed_by=world["live"], claimed_at=now)

    qs = Session.objects.filter(pk__in=[s.pk for s in rows]).select_related("runner_binding")
    want = {s.pk: (bool(s._turn_open), int(s._queued_turns or 0),
                   Runner._meta.pk.to_python(s._working_runner_id) if s._working_runner_id else None)
            for s in session_state.with_state(qs)}
    with CaptureQueriesContext(connection) as q:
        primed = session_state.prime_state(list(qs))
    got = {s.pk: (s._turn_open, s._queued_turns, s._working_runner_id) for s in primed}
    assert got == want
    assert want[rows[1].pk] == (True, 0, world["live"].pk) and want[rows[3].pk][2] == world["live"].pk
    assert sum("harness_turn" in x["sql"] for x in q.captured_queries) == 1


def test_the_list_query_asks_no_turn_subquery_of_the_rows_it_ranks(world):
    """Only the page the list shows is asked its first turn and newest runner: the query that
    reads every session to rank them carries none of the per-row turn annotations."""
    for i in range(5):
        _session(world, i, world["live"])
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        resp = c.get("/api/me/sessions/?limit=2")
    assert resp.status_code == 200 and len(resp.json()) == 2
    ranked = [x["sql"] for x in ctx.captured_queries
              if x["sql"].lstrip().startswith('SELECT "canopy_sessions_session"."id", "canopy_sessions_session"."agent_id"')]
    per_row = ("_working_runner_id", "_turn_open", "_queued_turns", "_turn_mode", "_turn_origin",
               "_turn_by_agent", "_turn_runner_name")
    assert ranked and not any(f'AS "{name}"' in sql for sql in ranked for name in per_row)
    assert all(row["turn_runner_name"] == "live" for row in resp.json())


def test_only_the_shown_page_is_marked_and_once_for_every_organisation(world, monkeypatch):
    """Who is in a row, who started it, whether you read it only through the brain: none of it
    moves a row in the list, so it is asked of the rows the clamp keeps, once for the whole
    page — not once per organisation of every open session the clamp then drops (prod: four
    organisations of ~300 rows each, marked and walked up their parents, to show 200)."""
    from apps.canopy_sessions import api_read

    other = Workspace.objects.create(slug="other", display_name="Other", created_by=world["jj"])
    WorkspaceMembership.objects.create(workspace=other, user=world["jj"], role=WorkspaceMembership.OWNER)
    for i in range(4):
        _session(world, i, world["live"])
        s = Session.objects.create(workspace=other, created_by=world["jj"], title=f"o{i}")
        Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                            idempotency_key=uuid.uuid4().hex, status=Turn.DONE)
    marked = []
    real = api_read.mark_started_by_you
    monkeypatch.setattr(api_read, "mark_started_by_you", lambda rows, viewer: marked.append(len(rows)) or real(rows, viewer))
    c = Client()
    c.force_login(world["jj"])
    resp = c.get("/api/me/sessions/?limit=3")
    assert resp.status_code == 200 and len(resp.json()) == 3
    assert {r["workspace"] for r in c.get("/api/me/sessions/").json()} == {"dimagi", "other"}
    assert marked[0] == 3, marked
    assert all(r["started_by_you"] for r in resp.json())


def _organisation(user, slug):
    ws = Workspace.objects.create(slug=slug, display_name=slug, created_by=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role=WorkspaceMembership.OWNER)
    return ws


def test_an_organisation_with_no_open_session_costs_one_small_query(world):
    """Prod: 53 queries and half a second of Python for one list. The whole read rule (a 12 KB
    statement) was built, compiled, planned and run for every organisation the person is in, most
    of which hold no open session. Such a one is now asked only whether it holds any."""
    def whole_rule():  # the statements that ask the read rule of every session of an organisation
        c = Client()
        c.force_login(world["jj"])
        with CaptureQueriesContext(connection) as ctx:
            c.get("/api/me/sessions/")
        return sum("canopy_sessions_sessionparticipant" in q["sql"] and '"handoff_to_id"' in q["sql"]
                   and "ORDER BY" in q["sql"] for q in ctx.captured_queries)

    _session(world, 0, world["live"])
    before, _ = _list(world["jj"])
    empty = _organisation(world["jj"], "empty")
    closed = _organisation(world["jj"], "closed")
    Session.objects.create(workspace=closed, created_by=world["jj"], title="done", status=Session.ARCHIVED)
    after, rows = _list(world["jj"])
    assert [r["title"] for r in rows] == ["s0"]
    assert after == before + 2, (before, after)
    assert whole_rule() == 1
    # The check is about open sessions only while open ones are asked for.
    _, everything = _list(world["jj"], "/api/me/sessions/?state=all")
    assert {r["title"] for r in everything} == {"s0", "done"}
    # And it answers for the organisation as it is now.
    Session.objects.create(workspace=empty, created_by=world["jj"], title="new")
    _, rows = _list(world["jj"])
    assert {r["title"] for r in rows} == {"s0", "new"}


def test_a_second_organisation_with_sessions_costs_the_check_and_its_own_read(world):
    """What ranks the rows (runners, open turns, last messages) is read once for every organisation
    together, not once for each."""
    from apps.canopy_sessions.models import RunnerBinding

    here = _session(world, 0, world["live"])
    RunnerBinding.objects.create(session=here, runner=world["live"], session_key="k0", thread_key="t0")
    before, _ = _list(world["jj"])
    other = _organisation(world["jj"], "other")
    there = Session.objects.create(workspace=other, created_by=world["jj"], title="there")
    RunnerBinding.objects.create(session=there, runner=world["live"], session_key="k1", thread_key="t1")
    after, rows = _list(world["jj"])
    assert {r["title"] for r in rows} == {"s0", "there"}
    assert after == before + 2, (before, after)


@pytest.mark.parametrize("path", ["/api/me/sessions/", "/api/canopy-sessions/"])
def test_the_opening_and_last_message_are_not_asked_of_every_ranked_row(world, path):
    """The list ranks every open session and shows a page: the opening is read for the page, the
    last message only where no runner reports activity. Both still reach the row."""
    from apps.canopy_sessions.models import Message, RunnerBinding

    quiet, reported = _session(world, 0, world["live"]), _session(world, 1, world["live"])
    seen = timezone.now() - timezone.timedelta(hours=3)
    RunnerBinding.objects.create(session=reported, runner=world["live"], session_key="k", thread_key="t",
                                 last_interacted_at=seen)
    said = {}
    for s in (quiet, reported):
        Message.objects.create(session=s, role=Message.USER, typed=True, plaintext=f"please {s.title}", turn_index=0)
        said[s.title] = Message.objects.create(session=s, role=Message.ASSISTANT, plaintext="ok", turn_index=1)
    when = timezone.now() - timezone.timedelta(minutes=5)
    Message.objects.filter(pk__in=[m.pk for m in said.values()]).update(created_at=when)
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        rows = {r["title"]: r for r in c.get(path).json()}
    listing = [q["sql"] for q in ctx.captured_queries
               if "canopy_sessions_runnerbinding" in q["sql"] and "ORDER BY" in q["sql"]
               and '"canopy_sessions_session"."title"' in q["sql"]]
    assert listing and not any("canopy_sessions_message" in q for q in listing)
    assert {t: r["opening"] for t, r in rows.items()} == {"s0": "please s0", "s1": "please s1"}
    from django.utils.dateparse import parse_datetime
    assert parse_datetime(rows["s0"]["last_activity_at"]) == when
    assert parse_datetime(rows["s1"]["last_activity_at"]) == seen


def test_a_guests_app_conversation_is_listed_once_however_many_organisations_they_are_in(world):
    """A guest's app conversations pass the tenant gate whatever organisation is read
    (`access._guest_app_q`), so a plain join would list each one once per organisation."""
    from apps.agents import app_entries

    guest = get_user_model().objects.create_user(username="g", email="g@dimagi.com")
    _organisation(guest, "one")
    _organisation(guest, "two")
    WorkspaceMembership.objects.create(workspace=world["ws"], user=guest, role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"notes": {}}})
    s = Session.objects.create(workspace=world["ws"], created_by=guest, title="in the app", metadata={
        app_entries.WORKSPACE_APP_KEY: app_entries.stamp_of("dimagi", "notes")})
    _, rows = _list(guest)
    assert [r["id"] for r in rows] == [str(s.pk)]


def test_a_deeper_chain_of_parents_costs_one_small_query_a_level(world):
    """Prod: 13 of the list's 54 queries were "started by you" walking up the parents, five a level.
    Now a level costs the one read of its parents, and the rows and ancestors are judged together."""
    from apps.canopy_sessions import access

    bot = get_user_model().objects.create_user(username="bot", email="bot@dimagi.com")
    made = [Session.objects.create(workspace=world["ws"], created_by=world["jj"], title="root")]
    for i in range(6):
        made.append(Session.objects.create(workspace=world["ws"], created_by=bot, title=f"d{i}",
                                           parent_session=made[-1]))
    stray = Session.objects.create(workspace=world["ws"], created_by=bot, title="stray")

    def cost(rows):
        with CaptureQueriesContext(connection) as ctx:
            assert access.started_by_you_among(world["jj"], rows) == {r.pk for r in rows if r != stray}
        return len(ctx.captured_queries)

    assert cost([made[1], stray]) == 2  # its parent, then the judgement
    assert cost([made[6], stray]) == 7  # six levels, then the judgement
    # A loop of parents ends.
    Session.objects.filter(pk=stray.pk).update(parent_session=stray)
    assert access.started_by_you_among(world["jj"], [Session.objects.get(pk=stray.pk)]) == set()


def test_ranking_reads_no_tail(world):
    """The feed's reply reads a runner's tail, for the rows shown: ranking decoded every open one."""
    from apps.canopy_sessions.models import RunnerBinding

    for i in range(3):
        RunnerBinding.objects.create(session=_session(world, i, world["live"]), runner=world["live"],
                                     session_key=f"k{i}", thread_key=f"t{i}",
                                     last_interacted_at=timezone.now() - timezone.timedelta(minutes=i),
                                     tail=[{"role": "assistant", "text": f"a{i}"}])
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        rows = c.get("/api/me/sessions/?reply=true&limit=1").json()
    assert [r["last_reply"] for r in rows if r["agent_spoke_last"]] == ["a0"]
    tails = [q["sql"] for q in ctx.captured_queries if '"canopy_sessions_runnerbinding"."tail"' in q["sql"]]
    assert len(tails) == 1 and 'FROM "canopy_sessions_runnerbinding"' in tails[0], tails  # not the list's own read


def test_a_page_finds_each_turn_a_row_tells_of_once(world):
    """Prod: the page's query found a session's first and newest turn again for every column it wanted
    of them, fifteen subqueries a row. It finds which turns, then reads those turns."""
    for i in range(3):
        _session(world, i, world["live"])
    Turn.objects.update(turn_mode="manual")  # what the claim stamps
    c = Client()
    c.force_login(world["jj"])
    with CaptureQueriesContext(connection) as ctx:
        rows = c.get("/api/me/sessions/?reply=true").json()
    assert {(r["turn_origin"], r["turn_runner_name"]) for r in rows} == {(Turn.ORIGIN_CANOPY_WEB_CHAT, "live")}
    page = [q["sql"] for q in ctx.captured_queries if '"_opening"' in q["sql"]]
    assert len(page) == 1
    assert page[0].count('FROM "harness_turn"') == 4, page[0]  # first, last claimed, team mail, newest


def test_open_sessions_are_all_the_read_rule_judges(world):
    """`state=active` is inside the read rule's own subquery, not only beside it: the rule was judged
    for every session a workspace ever held, and the archived ones dropped after."""
    _session(world, 0, world["live"])
    c = Client()
    c.force_login(world["jj"])

    def rule(path):
        with CaptureQueriesContext(connection) as ctx:
            assert c.get(path).status_code == 200
        sql = next(q["sql"] for q in ctx.captured_queries
                   if "canopy_sessions_sessionparticipant" in q["sql"] and '"handoff_to_id"' in q["sql"])
        return sql.count(""""status" = 'active'""")

    assert rule("/api/me/sessions/") == 2
    assert rule("/api/me/sessions/?state=all") == 0
