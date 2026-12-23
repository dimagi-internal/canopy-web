"""The API surfaces what the RunnerBinding already held.

Three cases:
  1. a row shows activity time, not `created_at` (when the report sweep first
     NOTICED the session), so a long-dead repo and a live one do not both read "4h ago";
  2. opening a runner-discovered session shows its rolling tail, not "Start the
     conversation";
  3. sending into one reuses its emdash session rather than spawning a FRESH one,
     though the turn's thread_key is the canopy Session id and the binding is keyed
     `emdash:<task>`.
"""
import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


def _ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    runner = Runner.objects.create(
        name="jj-mbp", workspace=ws, location=Runner.LOCAL, owner=user,
        host="jj@mbp", status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
    )
    c = Client(); c.force_login(user)
    return user, ws, runner, c


def _discovered(ws, runner, *, key="ace-demo", tail=None, last=None, thread_key=None, host=None):
    s = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title=key, project="ace")
    RunnerBinding.objects.create(
        session=s, runner=runner, session_key=key,
        thread_key=(f"emdash:{key}" if thread_key is None else thread_key),
        host=(runner.host if host is None else host),
        tail=tail or [], last_interacted_at=last,
        # The report sweep stamps live_seen_at every tick regardless of activity
        # (see staleness.py) — a real reported binding is always "seen just now",
        # independent of how stale its last_interacted_at is.
        live_seen_at=timezone.now(),
    )
    return s


# --- 1. the timestamp bug -------------------------------------------------

def test_last_activity_uses_binding_not_row_creation():
    """created_at is when canopy first NOTICED it — identical across a sweep."""
    _u, ws, runner, c = _ctx()
    recent = timezone.now() - dt.timedelta(minutes=3)
    stale = timezone.now() - dt.timedelta(days=6)
    live = _discovered(ws, runner, key="canopy-web", last=recent)
    dead = _discovered(ws, runner, key="reef", last=stale)

    rows = {r["id"]: r for r in c.get("/api/canopy-sessions/").json()}
    assert rows[str(live.id)]["last_activity_at"][:16] == recent.isoformat()[:16]
    assert rows[str(dead.id)]["last_activity_at"][:16] == stale.isoformat()[:16]
    # the actual symptom: they must NOT report the same age
    assert rows[str(live.id)]["last_activity_at"] != rows[str(dead.id)]["last_activity_at"]


def test_list_sorted_by_real_activity_not_creation():
    _u, ws, runner, c = _ctx()
    old = _discovered(ws, runner, key="old", last=timezone.now() - dt.timedelta(days=2))
    new = _discovered(ws, runner, key="new", last=timezone.now() - dt.timedelta(minutes=1))
    ids = [r["id"] for r in c.get("/api/canopy-sessions/").json()]
    assert ids.index(str(new.id)) < ids.index(str(old.id))
    assert str(old.id) in ids


def test_web_session_falls_back_to_newest_message():
    user, ws, _r, c = _ctx()
    s = Session.objects.create(workspace=ws, created_by=user, origin=Session.ORIGIN_WEB, title="web")
    msg_at = timezone.now() - dt.timedelta(minutes=2)
    m = Message.objects.create(session=s, turn_index=0, role=Message.USER, plaintext="hi")
    Message.objects.filter(pk=m.pk).update(created_at=msg_at)
    row = next(r for r in c.get("/api/canopy-sessions/").json() if r["id"] == str(s.id))
    assert row["last_activity_at"][:16] == msg_at.isoformat()[:16]


# --- 2. the blank-panel bug ----------------------------------------------

def test_discovered_session_renders_its_binding_tail():
    """No Message rows yet — the panel must still open with recent context."""
    _u, ws, runner, c = _ctx()
    tail = [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]
    s = _discovered(ws, runner, tail=tail, last=timezone.now())
    body = c.get(f"/api/canopy-sessions/{s.id}").json()
    assert [m["plaintext"] for m in body["messages"]] == ["q1", "a1"]
    # negative indices: order before any real row, never collide with a backfill (0..n)
    assert [m["turn_index"] for m in body["messages"]] == [-2, -1]


def test_real_rows_win_over_the_tail():
    _u, ws, runner, c = _ctx()
    s = _discovered(ws, runner, tail=[{"role": "assistant", "text": "stale tail"}])
    Message.objects.create(session=s, turn_index=0, role=Message.USER, plaintext="real")
    body = c.get(f"/api/canopy-sessions/{s.id}").json()
    assert [m["plaintext"] for m in body["messages"]] == ["real"]


# --- 3. the "spawned a new session" bug ----------------------------------

def test_send_reuses_the_bindings_thread_key():
    """Sending str(session.id) matched no binding -> runner spawned a fresh session."""
    from apps.canopy_sessions import send
    user, ws, runner, _c = _ctx()
    s = _discovered(ws, runner, key="ace-demo")
    _msg, turn = send.send_message(session=s, user=user, text="hello", client_id="c1")
    assert turn.origin_ref["thread_key"] == "emdash:ace-demo"     # the LIVE session
    assert turn.origin_ref["chat_session_id"] == str(s.id)        # bridge target unchanged


def test_web_session_send_still_keys_on_the_session_id():
    from apps.canopy_sessions import send
    user, ws, _r, _c = _ctx()
    s = Session.objects.create(workspace=ws, created_by=user, origin=Session.ORIGIN_WEB, title="web")
    _msg, turn = send.send_message(session=s, user=user, text="hello", client_id="c1")
    assert turn.origin_ref["thread_key"] == str(s.id)


# --- report path heals a legacy binding without stealing one --------------

def test_report_fills_empty_identity_but_never_overwrites():
    from types import SimpleNamespace
    from apps.harness.session_sync import replace_reported_sessions
    _u, ws, runner, _c = _ctx()
    legacy = _discovered(ws, runner, key="legacy", thread_key="", host="")   # pre-fold row
    owned = _discovered(ws, runner, key="owned", thread_key="phone:jj:echo")

    rep = lambda k: SimpleNamespace(emdash_task=k, project="ace", status="running",
                                    last_interacted_at=None, recent_messages=[])
    replace_reported_sessions(runner, ws, [rep("legacy"), rep("owned")])

    healed = RunnerBinding.objects.get(session=legacy)
    assert healed.thread_key == "emdash:legacy" and healed.host == runner.host  # filled
    assert healed.reusable_by(runner) is True                                   # now reusable
    assert RunnerBinding.objects.get(session=owned).thread_key == "phone:jj:echo"  # NOT stolen


# --- session naming: the emdash task, not a thread_key hash ---------------

def test_display_name_prefers_the_emdash_task_over_a_hash_title():
    """Regression: an agent turn with no explicit thread_key gets an opaque hash
    thread_key; _thread_session titled the row with it, so the Sessions list showed
    '19f91250349ec91b' instead of the task the human sees in emdash."""
    _u, ws, runner, c = _ctx()
    s = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="19f91250349ec91b")
    RunnerBinding.objects.create(
        session=s, runner=runner, session_key="echo-manager-sync-0723-1649",
        thread_key="19f91250349ec91b", host=runner.host, live_seen_at=timezone.now(),
    )
    row = next(r for r in c.get("/api/canopy-sessions/").json() if r["id"] == str(s.id))
    assert row["title"] == "echo-manager-sync-0723-1649"


def test_record_session_retitles_a_hash_named_session():
    from apps.harness.session_sync import record_session
    _u, ws, runner, _c = _ctx()
    # _binding_for_thread matches a PROJECT thread on session.project + workspace
    s = Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER,
                               project="echo", title="19f91250349ec91b")
    RunnerBinding.objects.create(session=s, runner=runner, session_key="",
                                thread_key="19f91250349ec91b", host=runner.host)
    record_session(None, "19f91250349ec91b", runner=runner, project="echo",
                   workspace=ws, session_key="echo-manager-sync-0723-1649")
    s.refresh_from_db()
    assert s.title == "echo-manager-sync-0723-1649"


def test_record_session_never_clobbers_a_human_chat_title():
    from apps.harness.session_sync import record_session
    user, ws, runner, _c = _ctx()
    s = Session.objects.create(workspace=ws, created_by=user, origin=Session.ORIGIN_WEB,
                               project="echo", title="labs chat smoke")
    RunnerBinding.objects.create(session=s, runner=runner, session_key="",
                                 thread_key="19f91250349ec91b", host=runner.host)
    record_session(None, "19f91250349ec91b", runner=runner, project="echo", workspace=ws,
                   session_key="some-emdash-task")
    s.refresh_from_db()
    assert s.title == "labs chat smoke"


# --- 4. a session that changed machines keeps its real age ----------------

def _cloud(ws, user):
    return Runner.objects.create(
        name="cloud-1", workspace=ws, kind=Runner.CLOUD, owner=user, host="cloud-1",
        status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
        capabilities={"sessions": True, "canopy_sessions": True},
    )


def _worked_on_a_laptop_days_ago(ws, runner, user):
    s = _discovered(ws, runner, last=timezone.now() - dt.timedelta(days=4))
    s.created_by = user
    s.save(update_fields=["created_by"])
    Message.objects.create(session=s, turn_index=0, role=Message.USER, plaintext="today")
    return s


def _age(c, s):
    row = next(r for r in c.get("/api/canopy-sessions/").json() if r["id"] == str(s.id))
    return timezone.now() - dt.datetime.fromisoformat(row["last_activity_at"])


def test_a_transfer_drops_the_old_boxs_activity_time():
    from apps.canopy_sessions import placement
    user, ws, runner, c = _ctx()
    s = _worked_on_a_laptop_days_ago(ws, runner, user)
    assert _age(c, s) > dt.timedelta(days=3)
    placement.transfer_session(session=s, placement=str(_cloud(ws, user).id), user=user)
    assert _age(c, s) < dt.timedelta(minutes=5)


def test_another_box_recording_the_thread_drops_it_and_the_same_box_keeps_it():
    from apps.harness import session_sync
    user, ws, runner, c = _ctx()
    s = _worked_on_a_laptop_days_ago(ws, runner, user)
    record = dict(project="ace", workspace=ws, session_key="ace-demo")
    session_sync.record_session(None, "emdash:ace-demo", runner=runner, **record)
    assert _age(c, s) > dt.timedelta(days=3)
    session_sync.record_session(None, "emdash:ace-demo", runner=_cloud(ws, user), **record)
    assert _age(c, s) < dt.timedelta(minutes=5)


def test_the_repair_clears_only_runners_that_never_report():
    import importlib

    from django.apps import apps as registry
    user, ws, runner, _c = _ctx()
    Runner.objects.filter(pk=runner.pk).update(sessions_reported_at=timezone.now())
    when = timezone.now() - dt.timedelta(days=4)
    laptop = _discovered(ws, runner, key="on-laptop", last=when)
    moved = _discovered(ws, _cloud(ws, user), key="moved", last=when)
    importlib.import_module(
        "apps.canopy_sessions.migrations.0087_clear_moved_last_interacted").clear(registry, None)
    laptop.runner_binding.refresh_from_db()
    moved.runner_binding.refresh_from_db()
    assert laptop.runner_binding.last_interacted_at == when
    assert moved.runner_binding.last_interacted_at is None
