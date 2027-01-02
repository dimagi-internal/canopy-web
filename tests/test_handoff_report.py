"""How transfers went across many sessions (`canopy_sessions/handoff_report.py`,
`GET /api/canopy-sessions/handoff-report`).

Rotating runners moves live sessions in bulk, so a box's (and the fleet's) transfer
outcomes have to be readable at once, not one session's `/handoffs` at a time. The
report counts each step (capture, restore, close), times them, lists the transfers
that lost or risked their work with the rows' own reason — and never says anything
about a session its caller could not read.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions import handoff_report
from apps.canopy_sessions import placement as session_placement
from apps.canopy_sessions.models import RunnerBinding, Session, SessionHandoff
from apps.harness.models import Runner, RunnerAdmin, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

URL = "/api/canopy-sessions/handoff-report"
CAPS = {"sessions": True, "projects": ["canopy-web"]}


@built_once
def ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    now = timezone.now()

    def box(name, kind=Runner.CLOUD):
        return Runner.objects.create(name=name, workspace=ws, kind=kind, status=Runner.ONLINE,
                                     last_heartbeat_at=now, owner=user, host=name,
                                     capabilities=CAPS)

    c = Client()
    c.force_login(user)
    return SimpleNamespace(user=user, ws=ws, a=box("cloud-a"), b=box("cloud-b"),
                           c_box=box("cloud-c"), c=c, now=now)


def _session(ctx, title="task", *, runner=None, created_by="me", origin=Session.ORIGIN_WEB):
    s = Session.objects.create(workspace=ctx.ws, title=title, origin=origin,
                               created_by=ctx.user if created_by == "me" else created_by)
    RunnerBinding.objects.create(session=s, runner=runner or ctx.b, session_key=title,
                                 thread_key=str(s.id))
    return s


def _handoff(ctx, s, *, source=None, target=None, ago=dt.timedelta(hours=2), **fields):
    """A transfer that started `ago`; `settle_after` / `restore_after` time its steps."""
    created = ctx.now - ago
    settle_after = fields.pop("settle_after", None)
    restore_after = fields.pop("restore_after", None)
    with_turn = fields.pop("with_turn", True)
    h = SessionHandoff.objects.create(session=s, source_runner=source or ctx.a,
                                      target_runner=target or ctx.b,
                                      source_session_key=fields.pop("source_session_key", s.title),
                                      **fields)
    update = {"created_at": created}
    if settle_after is not None:
        update["settled_at"] = created + settle_after
        if with_turn:
            update["turn"] = Turn.objects.create(
                chat_session=s, workspace=ctx.ws, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                idempotency_key=f"t-{h.id}", status=Turn.DONE)
    if restore_after is not None:
        update["restored_at"] = created + restore_after
    SessionHandoff.objects.filter(pk=h.pk).update(**update)
    h.refresh_from_db()
    return h


def _get(ctx, **params):
    r = ctx.c.get(URL, params)
    assert r.status_code == 200, r.content
    return r.json()


def test_each_step_is_counted_timed_and_its_problems_listed(ctx):
    M = dt.timedelta(minutes=1)  # noqa: N806 — a unit
    good = _handoff(ctx, _session(ctx, "good"), capture_status=SessionHandoff.CAPTURED, settle_after=M,
                    restore_status=SessionHandoff.RESTORED, restore_after=3 * M, close_status=SessionHandoff.CLOSED)
    _handoff(ctx, _session(ctx, "good2"), capture_status=SessionHandoff.CAPTURED, settle_after=2 * M,
             restore_status=SessionHandoff.RESTORED, restore_after=5 * M, close_status=SessionHandoff.CLOSED)
    asleep = _handoff(ctx, _session(ctx, "asleep"), capture_status=SessionHandoff.UNREACHABLE,
                      capture_note="cloud-a is offline — not answering, so nothing was packed",
                      settle_after=dt.timedelta(0), close_status=SessionHandoff.PENDING)
    mismatch = _handoff(ctx, _session(ctx, "mismatch"), capture_status=SessionHandoff.CAPTURED, settle_after=M,
                        restore_status=SessionHandoff.MISMATCH, restore_after=4 * M,
                        restore_report={"ok": False, "restored": True, "mismatch": "HEAD differs"},
                        close_status=SessionHandoff.KEPT, close_error="left open: cloud-b could not restore")
    sensitive = _handoff(ctx, _session(ctx, "sensitive"), capture_status=SessionHandoff.NOT_ASKED,
                         capture_note="this is a sensitive conversation, and canopy-web never "
                                      "holds a sensitive conversation's work",
                         settle_after=dt.timedelta(0), close_status=SessionHandoff.KEPT,
                         close_error="left open: a sensitive conversation's work")
    _handoff(ctx, _session(ctx, "nothing-open"), capture_status=SessionHandoff.NOT_ASKED,
             capture_note="cloud-a had no open session to pack", source_session_key="",
             settle_after=dt.timedelta(0))
    closing = _handoff(ctx, _session(ctx, "closing"), capture_status=SessionHandoff.CAPTURED, settle_after=M,
                       restore_status=SessionHandoff.RESTORED, restore_after=2 * M, close_status=SessionHandoff.PENDING,
                       close_error="still in the sidebar after the delete")
    stuck = _handoff(ctx, _session(ctx, "stuck"), capture_status=SessionHandoff.CAPTURED, settle_after=M,
                     restore_status=SessionHandoff.PENDING)
    _handoff(ctx, _session(ctx, "packing"), capture_status=SessionHandoff.PENDING, ago=dt.timedelta(minutes=1))
    _handoff(ctx, _session(ctx, "moved-again"), capture_status=SessionHandoff.PENDING,
             settle_after=M, with_turn=False, capture_note="superseded: the session moved again")
    _handoff(ctx, _session(ctx, "long-ago"), capture_status=SessionHandoff.FAILED, ago=dt.timedelta(days=9))

    out = _get(ctx)
    assert out["total"] == 10, "the transfer from 9 days ago is outside the default window"
    assert out["capture"] == {"packed": 5, "packing": 1, "no_snapshot": 3, "superseded": 1}
    assert out["no_snapshot_reasons"]["unreachable"] == 1
    assert out["no_snapshot_reasons"]["sensitive"] == 1
    assert out["no_snapshot_reasons"]["no_open_session"] == 1
    assert out["restore"] == {"verified": 3, "mismatch": 1, "failed": 0, "pending": 1, "none": 5}
    assert out["close"] == {"closed": 2, "pending": 1, "failed": 1, "kept": 2, "none": 4}
    for step in ("capture", "restore", "close"):
        assert sum(out[step].values()) == out["total"]
    # Ask -> settled over the 8 settled, not superseded: 0,0,0,1,1,1,1,2 minutes.
    assert out["time_to_settle"] == {"count": 8, "median_seconds": 60.0, "p90_seconds": 120.0}
    # Ask -> verified restore: 2, 3, 5 minutes.
    assert out["time_to_restore"] == {"count": 3, "median_seconds": 180.0, "p90_seconds": 300.0}

    by_id = {p["handoff_id"]: p for p in out["problems"]}
    # A sensitive conversation's NO SNAPSHOT is by design, but the task it leaves open on
    # the old box still needs a person (as its alert says); nothing open to pack is fine.
    assert set(by_id) == {str(asleep.id), str(mismatch.id), str(sensitive.id), str(closing.id),
                          str(stuck.id)}
    assert by_id[str(sensitive.id)]["problems"] == ["kept_open"]
    assert str(good.id) not in by_id
    assert by_id[str(asleep.id)]["problems"] == ["no_snapshot"]
    assert "not answering" in by_id[str(asleep.id)]["reason"]
    assert by_id[str(mismatch.id)]["problems"] == ["restore_mismatch", "kept_open"]
    assert "HEAD differs" in by_id[str(mismatch.id)]["reason"]
    assert by_id[str(mismatch.id)]["session_title"] == "mismatch"
    assert by_id[str(mismatch.id)]["source_runner"] == "cloud-a"
    assert by_id[str(mismatch.id)]["target_runner"] == "cloud-b"
    assert by_id[str(closing.id)]["problems"] == ["close_failed"]
    assert "sidebar" in by_id[str(closing.id)]["reason"]
    assert by_id[str(stuck.id)]["problems"] == ["restore_stuck"]
    assert out["problem_total"] == 5 and not out["problems_truncated"]
    assert out["problem_counts"]["kept_open"] == 2


def test_filters_by_source_and_target_runner_by_id_or_name(ctx):
    _handoff(ctx, _session(ctx, "a-to-b"), source=ctx.a, target=ctx.b, capture_status=SessionHandoff.CAPTURED)
    _handoff(ctx, _session(ctx, "a-to-c", runner=ctx.c_box), source=ctx.a, target=ctx.c_box,
             capture_status=SessionHandoff.CAPTURED)
    _handoff(ctx, _session(ctx, "c-to-b"), source=ctx.c_box, target=ctx.b,
             capture_status=SessionHandoff.CAPTURED)
    assert _get(ctx, source_runner="cloud-a")["total"] == 2
    assert _get(ctx, source_runner=str(ctx.a.id))["total"] == 2
    assert _get(ctx, target_runner="cloud-b")["total"] == 2
    assert _get(ctx, source_runner="cloud-a", target_runner=str(ctx.c_box.id))["total"] == 1
    assert _get(ctx, source_runner="no-such-box")["total"] == 0


def test_window_and_limits(ctx):
    for i in range(3):
        _handoff(ctx, _session(ctx, f"bad{i}"), capture_status=SessionHandoff.TIMED_OUT,
                 capture_note="cloud-a did not hand over its work within 3 minutes",
                 ago=dt.timedelta(days=i * 4 + 1))
    assert _get(ctx)["total"] == 2
    since = (ctx.now - dt.timedelta(days=20)).isoformat()
    out = _get(ctx, since=since, problem_limit=1)
    assert out["total"] == 3 and out["problem_total"] == 3
    assert len(out["problems"]) == 1 and out["problems_truncated"]
    assert out["no_snapshot_reasons"]["timed_out"] == 3
    assert ctx.c.get(URL, {"since": ctx.now.isoformat(),
                           "until": (ctx.now - dt.timedelta(days=1)).isoformat()}).status_code == 422
    assert ctx.c.get(URL, {"since": (ctx.now - dt.timedelta(days=200)).isoformat()}).status_code == 422
    assert ctx.c.get(URL, {"problem_limit": 9999}).status_code == 422


def test_a_caller_sees_only_transfers_of_sessions_they_may_read(ctx):
    """Being in the workspace reads nobody's sessions, so it reads nobody's transfers."""
    mine = _handoff(ctx, _session(ctx, "mine"), capture_status=SessionHandoff.FAILED,
                    capture_note="cloud-a could not pack its work: disk full")
    other = User.objects.create_user("pat", "pat@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=other, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(other)
    out = c.get(URL).json()
    assert out["total"] == 0 and out["problems"] == []
    # Made a participant, they see it, and only it.
    from apps.canopy_sessions.models import SessionParticipant

    SessionParticipant.objects.create(session=mine.session, user=other, role=SessionParticipant.VIEWER)
    out = c.get(URL).json()
    assert out["total"] == 1 and out["problems"][0]["session_id"] == str(mine.session_id)


def test_a_runner_admin_sees_the_discovered_sessions_on_their_box(ctx):
    """Leg 6 of the session ACL, unchanged: the box's admin reads its runner-discovered
    sessions (so they can move them off), and nothing else about it."""
    admin = User.objects.create_user("ops", "ops@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=admin, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    RunnerAdmin.objects.create(runner=ctx.b, user=admin)
    discovered = _session(ctx, "found-on-b", created_by=None, origin=Session.ORIGIN_RUNNER)
    _handoff(ctx, discovered, capture_status=SessionHandoff.CAPTURED)
    _handoff(ctx, _session(ctx, "a-person's-chat"), capture_status=SessionHandoff.CAPTURED)
    c = Client()
    c.force_login(admin)
    out = c.get(URL, {"target_runner": "cloud-b"}).json()
    assert out["total"] == 1


def test_a_sensitive_or_deleted_sessions_title_is_not_served(ctx, monkeypatch):
    from apps.harness import sensitivity

    secret = _session(ctx, "patient-123 follow-up")
    deleted = _session(ctx, "what they deleted")
    Session.objects.filter(pk=deleted.pk).update(content_deleted_at=ctx.now)
    for s in (secret, deleted):
        _handoff(ctx, s, capture_status=SessionHandoff.FAILED, capture_note="could not pack")
    monkeypatch.setattr(sensitivity, "is_sensitive",
                        lambda obj: getattr(obj, "pk", None) == secret.pk)
    out = _get(ctx)
    assert {p["session_title"] for p in out["problems"]} == {""}


def test_a_real_transfer_reads_as_the_report_says(ctx):
    """End to end through `transfer_session`: an offline source is NO SNAPSHOT."""
    s = _session(ctx, "live", runner=ctx.a)
    Runner.objects.filter(pk=ctx.a.pk).update(status=Runner.DISCONNECTED,
                                              last_heartbeat_at=ctx.now - dt.timedelta(hours=1))
    session_placement.transfer_session(session=s, placement=str(ctx.b.id), user=ctx.user)
    out = _get(ctx, source_runner="cloud-a")
    assert out["total"] == 1 and out["capture"]["no_snapshot"] == 1
    assert out["no_snapshot_reasons"]["unreachable"] == 1
    assert out["problems"][0]["problems"] == ["no_snapshot"]


def test_percentiles_are_nearest_rank():
    assert handoff_report._percentiles([]) == {"count": 0, "median_seconds": None,
                                               "p90_seconds": None}
    assert handoff_report._percentiles([5.0]) == {"count": 1, "median_seconds": 5.0,
                                                  "p90_seconds": 5.0}
    xs = [float(i) for i in range(1, 11)]
    assert handoff_report._percentiles(xs) == {"count": 10, "median_seconds": 5.0,
                                               "p90_seconds": 9.0}


def test_the_time_nobody_wrote_is_not_a_transfers(ctx):
    """An idle session is parked once packed, and woken by the next message: here fifty minutes later."""
    M = dt.timedelta(minutes=1)  # noqa: N806 — a unit
    h = _handoff(ctx, _session(ctx, "idle"), capture_status=SessionHandoff.CAPTURED, settle_after=51 * M,
                 restore_status=SessionHandoff.RESTORED, restore_after=52 * M, close_status=SessionHandoff.CLOSED)
    SessionHandoff.objects.filter(pk=h.pk).update(parked_at=h.created_at + M)
    out = _get(ctx)
    assert out["time_to_settle"]["median_seconds"] == 60 and out["time_to_restore"]["median_seconds"] == 60
