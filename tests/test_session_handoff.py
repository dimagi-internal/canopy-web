"""A transfer carries the WORK, not just the conversation (`canopy_sessions/handoff.py`).

Moving a session by reading another macOS user's disk works only on one laptop,
gives the new session a cold brief, and leaves ghost tasks behind. Here the
source runner packs its own worktree (it still has a working runner when its
Claude account is out of tokens), the target restores it before its agent acts,
and the source's task is closed only once the work is safely elsewhere.

The packing is real git in runner/canopy_runner/tests/test_handoff.py; this is
the server's flow, driven through the runner protocol the way a box drives it.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import re
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import handoff
from apps.canopy_sessions import placement as session_placement
from apps.canopy_sessions.models import HandoffArchive, Message, RunnerBinding, Session, SessionHandoff
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from apps.harness.session_sync import replace_reported_sessions
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

CAPS = {"sessions": True, "projects": ["canopy-web"]}
ARCHIVE = b"\x1f\x8b pretend tar.gz " * 1000


def _manifest(**over):
    m = {"format": 1, "repo": "github.com/dimagi-internal/canopy-web", "branch": "feature/x",
         "head": "a" * 40, "upstream": "", "local_commits": 2,
         "staged_files": ["apps/a.py"], "unstaged_files": ["apps/b.py"],
         "untracked_files": ["notes.md"], "skipped": [{"path": ".env.local",
                                                      "why": "its name says it holds a secret"}],
         "status": ["A  apps/a.py", " M apps/b.py", "?? notes.md"], "diff_sha256": "d",
         "transcript": None, "cwd": "/Users/hal/emdash/worktrees/x",
         "bytes": len(ARCHIVE), "sha256": hashlib.sha256(ARCHIVE).hexdigest()}
    m.update(over)
    return m


@built_once
def ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    now = timezone.now()
    source = Runner.objects.create(name="haldimagi-mbp-cdp", workspace=ws, kind=Runner.EMDASH,
                                   status=Runner.ONLINE, last_heartbeat_at=now, owner=user,
                                   host="hal@mbp", capabilities=CAPS)
    laptop = Runner.objects.create(name="jj-mbp-cdp", workspace=ws, kind=Runner.EMDASH,
                                   status=Runner.ONLINE, last_heartbeat_at=now, owner=user,
                                   host="jj@mbp", capabilities=CAPS)
    cloud = Runner.objects.create(name="cloud-ec2-1", workspace=ws, kind=Runner.CLOUD,
                                  status=Runner.ONLINE, last_heartbeat_at=now, owner=user,
                                  host="cloud-ec2-1", capabilities=CAPS)
    c = Client()
    c.force_login(user)
    return SimpleNamespace(user=user, ws=ws, source=source, laptop=laptop, cloud=cloud, c=c)


def _session(ctx, task="export-audit", runner=None):
    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title=task,
                               created_by=ctx.user)
    RunnerBinding.objects.create(session=s, runner=runner or ctx.source, session_key=task,
                                 emdash_project="canopy-web", host="hal@mbp",
                                 transcript_id="src-claude-uuid", thread_key=str(s.id))
    for i in (0, 64, 128):
        Message.objects.create(session=s, turn_index=i, role=Message.ASSISTANT, plaintext=f"r{i}")
    return s


def _upload(ctx, h, archive=ARCHIVE, manifest=None):
    half = len(archive) // 2
    for i, chunk in enumerate((archive[:half], archive[half:])):
        r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/archive",
                       data={"part": i, "parts": 2, "data": base64.b64encode(chunk).decode()},
                       content_type="application/json")
        assert r.status_code == 200, r.content
    r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
                   data={"ok": True, "manifest": manifest or _manifest()},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    h.refresh_from_db()
    return h


def _due(ctx, runner=None):
    r = ctx.c.get(f"/api/harness/runners/{(runner or ctx.source).id}/handoffs")
    assert r.status_code == 200, r.content
    return r.json()["handoffs"]


def _report(task, project="canopy-web"):
    return SimpleNamespace(emdash_task=task, project=project, status="in_progress",
                           last_interacted_at=None, recent_messages=[])


# --- the whole loop -------------------------------------------------------

def test_a_reachable_source_packs_the_target_restores_then_the_source_closes(ctx):
    s = _session(ctx)
    binding, turn = session_placement.transfer_session(session=s, placement=str(ctx.laptop.id),
                                                       brief="Ship the export audit.",
                                                       user=ctx.user)
    # Moved now, but the turn waits for the work.
    assert binding.runner_id == ctx.laptop.id and turn is None
    h = s.handoffs.get()
    assert h.capture_status == SessionHandoff.PENDING and h.source_session_key == "export-audit"
    (due,) = _due(ctx)
    assert due["capture"] and not due["close"] and due["session_key"] == "export-audit"

    # Until the source closes it, its report must not file the task as a NEW session.
    replace_reported_sessions(ctx.source, ctx.ws, [_report("export-audit")])
    assert Session.objects.filter(title="export-audit").count() == 1

    h = _upload(ctx, h)
    assert h.capture_status == SessionHandoff.CAPTURED and h.turn is not None
    turn = h.turn
    assert turn.pinned_runner_id == ctx.laptop.id
    assert "The work came with you" in turn.prompt
    assert "`feature/x`" in turn.prompt and "2 local commit(s)" in turn.prompt
    assert "`apps/a.py`" in turn.prompt and "`notes.md`" in turn.prompt
    assert "`.env.local`" in turn.prompt and "canopy-handoff.json" in turn.prompt
    assert "Ship the export audit." in turn.prompt and "NO SNAPSHOT" not in turn.prompt
    assert turn.origin_ref["handoff"] == {"id": str(h.id), "resume": False}
    # A laptop target opens a fresh Claude session: a new epoch above the history.
    binding.refresh_from_db()
    assert binding.index_offset > 128 and binding.transcript_id == ""
    assert _due(ctx) == [], "nothing to close until the target has the work"

    r = ctx.c.get(f"/api/harness/runners/{ctx.laptop.id}/handoffs/{h.id}/archive")
    assert r.status_code == 200 and r.content == ARCHIVE
    r = ctx.c.post(f"/api/harness/runners/{ctx.laptop.id}/handoffs/{h.id}/restored",
                   data={"report": {"ok": True, "restored": True, "mismatch": []}},
                   content_type="application/json")
    assert r.json()["restore_status"] == "restored"

    (due,) = _due(ctx)
    assert due["close"] and not due["capture"]
    r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/close-result",
                   data={"ok": True}, content_type="application/json")
    assert r.json()["close_status"] == "closed"
    assert _due(ctx) == []


def test_an_ace_web_session_stays_ace_web_work_when_it_moves(ctx):
    # `send.default_origin`: which product the work is, not which route asked.
    s = _session(ctx)
    s.metadata = {"source": "ace-web"}
    s.save(update_fields=["metadata"])
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    assert h.turn.origin == Turn.ORIGIN_ACE_WEB
    plain = _session(ctx, task="plain-chat")
    session_placement.transfer_session(session=plain, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, plain.handoffs.get())
    assert h.turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT


def test_only_the_boxes_in_the_transfer_reach_its_snapshot(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    r = ctx.c.get(f"/api/harness/runners/{ctx.cloud.id}/handoffs/{h.id}/archive")
    assert r.status_code == 404
    r = ctx.c.post(f"/api/harness/runners/{ctx.laptop.id}/handoffs/{h.id}/captured",
                   data={"ok": False, "error": "x"}, content_type="application/json")
    assert r.status_code == 404, "only the source answers for the source"


def test_a_paused_source_still_packs(ctx):
    """A box parked because its account is out of tokens is the motivating case."""
    ctx.source.status = Runner.PAUSED
    ctx.source.save(update_fields=["status"])
    assert ctx.source.is_reachable
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    assert s.handoffs.get().capture_status == SessionHandoff.PENDING


def test_an_offline_source_transfers_with_no_snapshot_and_packs_when_back(ctx):
    ctx.source.last_heartbeat_at = timezone.now() - dt.timedelta(hours=2)
    ctx.source.save(update_fields=["last_heartbeat_at"])
    s = _session(ctx)
    _b, turn = session_placement.transfer_session(session=s, placement=str(ctx.laptop.id),
                                                  user=ctx.user)
    assert turn is not None, "a source that cannot answer never holds the session hostage"
    assert "NO SNAPSHOT" in turn.prompt and "haldimagi-mbp-cdp is stale" in turn.prompt
    assert "NOT a record of the files" in turn.prompt
    assert "handoff" not in turn.origin_ref
    h = s.handoffs.get()
    assert h.capture_status == SessionHandoff.UNREACHABLE and h.close_status == "pending"

    # It comes back: it packs late, the snapshot is held, and then it may close.
    (due,) = _due(ctx)
    assert due["capture"]
    h = _upload(ctx, h)
    assert h.capture_status == SessionHandoff.CAPTURED and "after the transfer" in h.capture_note
    assert h.turn_id == turn.id, "the transfer already went; no second turn"
    (due,) = _due(ctx)
    assert due["close"]
    # ...and the person can put that late snapshot into the session on demand.
    turn.status = Turn.DONE
    turn.save(update_fields=["status"])
    r = ctx.c.post(f"/api/canopy-sessions/{s.id}/handoffs/{h.id}/restore")
    assert r.status_code == 200, r.content
    late = Turn.objects.filter(chat_session=s).exclude(pk=turn.pk).get()
    assert late.origin_ref["handoff"]["id"] == str(h.id) and late.pinned_runner_id == ctx.laptop.id


def test_a_source_that_never_answers_is_settled_by_the_clock(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    assert handoff.settle_overdue() == 0
    assert handoff.settle_overdue(now=timezone.now() + handoff.CAPTURE_WAIT
                                  + dt.timedelta(seconds=1)) == 1
    h = s.handoffs.get()
    assert h.capture_status == SessionHandoff.TIMED_OUT
    assert "NO SNAPSHOT" in h.turn.prompt and "within 3 minutes" in h.turn.prompt


def test_work_that_cannot_be_packed_keeps_the_source_task_open(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
                   data={"ok": False, "error": "the work is 31.0 MB packed, over the 24.0 MB cap"},
                   content_type="application/json")
    assert r.status_code == 200
    h.refresh_from_db()
    assert h.capture_status == SessionHandoff.FAILED and h.close_status == SessionHandoff.KEPT
    assert "NO SNAPSHOT" in h.turn.prompt and "31.0 MB" in h.turn.prompt
    assert _due(ctx) == [], "a task holding the only copy is never closed unasked"


def _could_not_pack(ctx, h):
    r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
                   data={"ok": False, "error": "the work is 61.2 MB packed, over the 24.0 MB cap"},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    h.refresh_from_db()


def _newer_code(ctx):
    ctx.source.code_committed_at = int(timezone.now().timestamp()) + 60
    ctx.source.save(update_fields=["code_committed_at"])


@pytest.mark.parametrize("before_the_field", [False, True])
def test_newer_runner_code_gets_one_more_try_at_a_pack_that_failed(ctx, before_the_field):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    _could_not_pack(ctx, h)
    if before_the_field:
        SessionHandoff.objects.filter(pk=h.pk).update(pack_failed_at=None)
    assert _due(ctx) == [], "the same code would fail the same way"

    _newer_code(ctx)
    (due,) = _due(ctx)
    assert due["capture"] and not due["close"]
    SessionHandoff.objects.filter(pk=h.pk).update(settled_at=timezone.now() - dt.timedelta(days=1))
    ctx.source.code_committed_at = int(timezone.now().timestamp()) - 60  # committed before this try
    ctx.source.save(update_fields=["code_committed_at"])
    _could_not_pack(ctx, h)
    assert h.close_status == SessionHandoff.KEPT and _due(ctx) == [], "one try for each version"


def test_a_later_try_that_fails_says_why_it_failed_this_time(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    _could_not_pack(ctx, h)
    _newer_code(ctx)
    assert _due(ctx)
    ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
               data={"ok": False, "error": "another reason"}, content_type="application/json")
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT and "another reason" in h.close_error


def test_a_pack_that_failed_after_the_move_timed_out_is_tried_again_too(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    handoff.settle_overdue(now=timezone.now() + handoff.CAPTURE_WAIT + dt.timedelta(seconds=1))
    h = s.handoffs.get()
    _could_not_pack(ctx, h)
    assert h.capture_status == SessionHandoff.TIMED_OUT and h.close_status == SessionHandoff.KEPT
    assert _due(ctx) == [], "the same code would fail the same way"
    _newer_code(ctx)
    (due,) = _due(ctx)
    assert due["capture"] and due["prove"]


CLEAN = {"local_commits": 0, "staged_files": [], "unstaged_files": [], "untracked_files": [], "skipped": []}


@pytest.mark.parametrize("over, closes", [
    (CLEAN, True),
    ({**CLEAN, "local_commits": 1}, False),
    ({**CLEAN, "untracked_files": ["notes.md"]}, False),
    ({**CLEAN, "skipped": [{"path": ".env.local", "why": "its name says it holds a secret"}]}, False),
])
def test_a_task_packed_at_last_closes_only_when_it_held_no_work(ctx, over, closes):
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    _could_not_pack(ctx, h)
    _newer_code(ctx)
    h = _upload(ctx, h, manifest=_manifest(**over))
    assert h.capture_status == SessionHandoff.CAPTURED
    alerts = alerts_handoff.reconcile(timezone.now())
    if closes:
        (due,) = _due(ctx)
        assert due["close"] and not due["capture"] and alerts == []
    else:
        assert _due(ctx) == [] and h.close_status == SessionHandoff.KEPT
        assert "restore it into the session" in alerts[0].details and "Leaving it breaks nothing" in alerts[0].body


@pytest.mark.parametrize("over, closes", [(CLEAN, True), ({**CLEAN, "untracked_files": ["notes.md"]}, False)])
def test_a_pack_an_older_instance_recorded_is_finished_by_the_migration(ctx, over, closes):
    """An instance older than 0092 recorded the pack and left the task kept as unpackable."""
    import importlib

    from django.apps import apps as registry

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    _could_not_pack(ctx, h)
    SessionHandoff.objects.filter(pk=h.pk).update(
        capture_status=SessionHandoff.CAPTURED, manifest=_manifest(**over))
    _newer_code(ctx)
    assert _due(ctx) == [], "packed, so never asked for again"
    importlib.import_module("apps.canopy_sessions.migrations.0093_finish_late_packs").forwards(registry, None)
    h.refresh_from_db()
    if closes:
        (due,) = _due(ctx)
        assert due["close"] and not due["capture"]
    else:
        assert h.close_status == SessionHandoff.KEPT and "restore it into the session" in h.close_error


def test_a_source_with_no_worktree_at_all_closes_and_holds_nothing(ctx):
    """No worktree means no work that could be lost: the task is not kept as "the only
    copy", so it never holds a machine that is being emptied."""
    from apps.canopy_sessions import runner_leave

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    r = ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
                   data={"ok": False, "nothing": True,
                         "error": "no worktree for this session on ip-172-31-86-194"},
                   content_type="application/json")
    assert r.status_code == 200
    h.refresh_from_db()
    assert h.capture_status == SessionHandoff.NOTHING and h.close_status == SessionHandoff.CLOSED
    assert runner_leave.owes(ctx.source) == (0, [])
    assert "Nothing to restore" in h.turn.prompt and "NO SNAPSHOT" not in h.turn.prompt
    assert "There was no unsaved work to bring." in handoff.move_notice(h)
    assert _due(ctx) == []


def test_a_directory_that_is_not_a_worktree_is_still_kept(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/captured",
               data={"ok": False, "error": "x on h is not a git worktree"},
               content_type="application/json")
    h.refresh_from_db()
    assert h.capture_status == SessionHandoff.FAILED and h.close_status == SessionHandoff.KEPT


def test_the_person_reads_one_line_and_the_agent_answers_in_one(ctx):
    """The move's prompt opens with the line the chat shows the person (fleet name and
    short machine id, never the runner's full name); the brief is folded behind it."""
    from apps.harness.models import RunnerAccountList, RunnerFleet, RunnerLeave

    creds = RunnerAccountList.objects.create(name="s", workspace=ctx.ws, owner=ctx.user)
    fleet = RunnerFleet.objects.create(name="dimagi-fleet-1", workspace=ctx.ws, owner=ctx.user,
                                       region="us-east-1", group_name="g", account_list=creds,
                                       status=RunnerFleet.ACTIVE)
    Runner.objects.filter(pk=ctx.source.pk).update(fleet=fleet, instance_id="i-045459acadd351330",
                                                    name="dimagi-fleet-1-045459acadd351330")
    Runner.objects.filter(pk=ctx.cloud.pk).update(fleet=fleet, instance_id="i-0ae8edb64bda2e39b",
                                                   name="dimagi-fleet-1-0ae8edb64bda2e39b")
    ctx.source.refresh_from_db()
    RunnerLeave.objects.create(runner=ctx.source, to_runner=ctx.cloud, started_by=ctx.user)
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.cloud.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    first, line, blank, *_rest = h.turn.prompt.split("\n")
    assert first == handoff.MOVE_MARK and blank == ""
    assert line == ("Moved to a new machine in dimagi-fleet-1 (0ae8ed) while the old one is "
                    "replaced. Your work came with it.")
    assert "ONE short line" in h.turn.prompt
    # The brief keeps its substance: the restore check and what was shipped.
    assert "canopy-handoff.json" in h.turn.prompt and "The work came with you" in h.turn.prompt


def test_a_move_names_the_working_files_that_stayed(ctx):
    """The person was told "Your work came with it." while a finished PDF was gone."""
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    sid = "0b8f5f8e-1111-2222-3333-444455556666"
    left = [{"path": f"{sid}/node_modules/", "why": "dependencies, caches or build output"},
            {"path": f"{sid}/out/report\n\nfinal.pdf", "why": "over 8 MB"},
            {"path": f"{sid}/frames.zip", "why": "over 8 MB"}, {"path": f"{sid}/db.sqlite", "why": "over 8 MB"}]
    manifest = {**_manifest(), "scratch": {"files": {}, "left": left, "left_count": 9},
                "clones_left": [{"path": "/tmp/x/labs", "repo": "", "why": "too big"}]}
    h = _upload(ctx, s.handoffs.get(), manifest=manifest)
    line = h.turn.prompt.split("\n")[1]
    assert line == ("Moved to jj-mbp-cdp. Your work came with it, except the clone labs, out/report final.pdf, "
                    "frames.zip and 6 more.")
    assert "never say nothing was lost" in h.turn.prompt


def test_folders_an_install_makes_again_are_not_said_to_be_lost(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    manifest = {**_manifest(), "scratch": {"files": {}, "left_count": 1, "left": [
        {"path": "0b8f/node_modules/", "why": "dependencies, caches or build output"}]}}
    h = _upload(ctx, s.handoffs.get(), manifest=manifest)
    assert h.turn.prompt.split("\n")[1].endswith("Your work came with it.")


def test_a_move_whose_work_did_not_come_says_so_in_its_line(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    handoff.record_capture(h, ok=False, manifest=None, error="too big")
    h.refresh_from_db()
    assert handoff.move_notice(h) == ("Moved to jj-mbp-cdp. Some unsaved work could not come "
                                      "with it — see what the agent was told.")


def test_a_cut_off_session_is_not_told_to_answer_in_one_line(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    SessionHandoff.objects.filter(pk=h.pk).update(carry_on=True)
    h.refresh_from_db()
    p = handoff.build_prompt(h, source_name="a", target_name="b", resumed=False)
    assert p.startswith(handoff.MOVE_MARK) and "ONE short line" not in p


def test_a_move_does_not_cancel_what_was_already_asked(ctx):
    """Told only to wait, a moved agent asked again for a go-ahead it already had. A message queued behind
    the move is its own turn, so the move leaves that one alone."""
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()

    def prompt():
        return handoff.build_prompt(h, source_name="a", target_name="b", resumed=False)

    assert "does not cancel" not in prompt(), "its work did not come: it reports that and waits"
    h.capture_status = SessionHandoff.NOTHING
    assert "does not cancel what the person already asked for" in prompt()
    assert "repeat nothing that reached outside" in prompt()
    Turn.objects.create(chat_session=s, agent=s.agent, origin=Turn.ORIGIN_API, prompt="ship it",
                        status=Turn.QUEUED, idempotency_key="queued-behind-the-move")
    assert "does not cancel" not in prompt()


def test_the_cold_fallback_prompt_is_a_programs_not_a_persons(ctx):
    from apps.canopy_sessions import transcript_read

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.cloud.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get(), manifest=_manifest(transcript={"session_id": "src-claude-uuid",
                                                                      "records": 40}))
    cold = h.turn.origin_ref["handoff"]["cold_prompt"]
    assert transcript_read._normalized_prompt(cold) in transcript_read.program_prompts(s)


def test_a_snapshot_that_does_not_match_its_checksum_is_refused(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get(), manifest=_manifest(sha256="0" * 64))
    assert h.capture_status == SessionHandoff.FAILED and "checksum" in h.capture_note
    assert not HandoffArchive.objects.filter(handoff=h).exists()


def test_a_failed_restore_keeps_the_source_open_and_raises_an_alert(ctx):
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    ctx.c.post(f"/api/harness/runners/{ctx.laptop.id}/handoffs/{h.id}/restored",
               data={"report": {"ok": False, "restored": True,
                                "mismatch": [{"what": "git status"}]}},
               content_type="application/json")
    h.refresh_from_db()
    assert h.restore_status == SessionHandoff.MISMATCH and h.close_status == SessionHandoff.KEPT
    assert _due(ctx) == []
    (raised,) = alerts_handoff.reconcile(timezone.now())
    assert raised.title == 'An old copy of a session started by jj@dimagi.com ("export-audit") is still open'
    assert "may not have copied across" in raised.body and "clears other files in time" in raised.body
    alert = SimpleNamespace(subject_key=raised.subject_key)
    assert [a.id for a in alerts_handoff.actions(alert, ctx.user)] == ["close", "dismiss"]
    alerts_handoff.perform(alert, ctx.user, "close")
    (due,) = _due(ctx)
    assert due["close"], "a person said close it anyway"


def test_an_old_copy_kept_for_a_clone_says_so_without_naming_it(ctx):
    """An administrator who may not read the chat sees the alert's words too."""
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    handoff.record_restore(h, {"ok": False, "restored": True, "mismatch": [
        {"what": "the clone /home/x/secret-plan", "why": "something is already there"}]})
    (raised,) = alerts_handoff.reconcile(timezone.now())
    assert "Some code it had been working on did not copy across" in raised.body
    assert "leave it: canopy keeps code that is saved nowhere else" in raised.body
    assert "secret-plan" not in raised.body and "secret-plan" in raised.details


def test_a_late_restore_that_succeeds_lets_the_source_close_its_kept_task(ctx):
    """A restore that failed KEPT the source's task (it held the only copy). Restored again
    and verified, the work is in the target: the source closes it, and stops holding its
    machine."""
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    handoff.record_restore(h, {"ok": False, "error": "commit dc05dcf75b41 is not on origin"})
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT and _due(ctx) == []

    Turn.objects.filter(chat_session=s).update(status=Turn.DONE)  # the transfer's turn ended
    handoff.restore_late(h, user=ctx.user)
    r = ctx.c.post(f"/api/harness/runners/{ctx.laptop.id}/handoffs/{h.id}/restored",
                   data={"report": {"ok": True, "restored": True}}, content_type="application/json")
    assert r.status_code == 200, r.content
    h.refresh_from_db()
    assert h.restore_status == SessionHandoff.RESTORED
    assert (h.close_status, h.close_error) == (SessionHandoff.PENDING, "")
    (due,) = _due(ctx)
    assert due["close"], "the source closes its task now"
    assert alerts_handoff.reconcile(timezone.now()) == []


def test_a_close_that_keeps_failing_is_an_alert_not_a_silent_column(ctx):
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    handoff.record_restore(h, {"ok": True, "restored": True})
    ctx.c.post(f"/api/harness/runners/{ctx.source.id}/handoffs/{h.id}/close-result",
               data={"ok": False, "error": 'emdash: task "export-audit" is still in the sidebar '
                                           "after the delete"},
               content_type="application/json")
    (raised,) = alerts_handoff.reconcile(timezone.now())
    assert "will not close" in raised.title and "still in the sidebar" in raised.details
    assert "It keeps trying" in raised.body and "close the old copy." not in raised.body
    (due,) = _due(ctx)
    assert due["close"] and "still in the sidebar" in due["close_error"], "it keeps retrying"


def test_a_cloud_target_resumes_the_conversation(ctx):
    s = _session(ctx)
    binding, _ = session_placement.transfer_session(session=s, placement=str(ctx.cloud.id),
                                                    user=ctx.user)
    h = s.handoffs.get()
    assert h.want_transcript
    (due,) = _due(ctx)
    assert due["transcript"]
    h = _upload(ctx, h, manifest=_manifest(transcript={"session_id": "src-claude-uuid",
                                                       "records": 40}))
    assert h.resume_planned
    binding.refresh_from_db()
    # Same Claude session continues: same ordinals, same transcript id, no new epoch.
    assert binding.index_offset == 0 and binding.transcript_id == "src-claude-uuid"
    ref = h.turn.origin_ref["handoff"]
    assert ref["resume"] is True and "FRESH session" in ref["cold_prompt"]
    assert "you have it in context" in h.turn.prompt
    assert "/Users/hal/emdash/worktrees/x" in h.turn.prompt
    # A resumed session has the conversation itself: no recap. Its cold fallback does.
    assert "What was said before the move" not in h.turn.prompt
    assert "What was said before the move" in ref["cold_prompt"]


def test_a_sensitive_conversations_work_is_never_packed(ctx, monkeypatch):
    from apps.harness import sensitivity

    monkeypatch.setattr(sensitivity, "is_sensitive", lambda obj: True)
    s = _session(ctx)
    _b, turn = session_placement.transfer_session(session=s, placement=str(ctx.laptop.id),
                                                  user=ctx.user)
    h = s.handoffs.get()
    assert h.capture_status == SessionHandoff.NOT_ASKED and h.close_status == SessionHandoff.KEPT
    assert "NO SNAPSHOT" in turn.prompt and "sensitive conversation" in turn.prompt
    assert _due(ctx) == []


# --- discovery and batch ---------------------------------------------------

def test_list_sessions_on_a_runner(ctx):
    a, b = _session(ctx, "one"), _session(ctx, "two")
    _session(ctx, "elsewhere", runner=ctx.laptop)
    r = ctx.c.get("/api/canopy-sessions/", {"runner": "haldimagi-mbp-cdp"})
    assert {x["id"] for x in r.json()} == {str(a.id), str(b.id)}


def test_transfer_all_moves_each_session_and_says_what_happened(ctx):
    a, b, busy = _session(ctx, "one"), _session(ctx, "two"), _session(ctx, "busy")
    Turn.objects.create(chat_session=busy, workspace=ctx.ws, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="busy", status=Turn.RUNNING, claimed_by=ctx.source)
    body = {"from_runner": "haldimagi-mbp-cdp", "to_runner": "jj-mbp-cdp", "dry_run": True}
    r = ctx.c.post("/api/canopy-sessions/transfer-all", data=body, content_type="application/json")
    assert r.status_code == 200, r.content
    assert {x["session_key"]: x["status"] for x in r.json()["results"]} == {
        "one": "would_move", "two": "would_move", "busy": "refused"}
    assert not SessionHandoff.objects.exists(), "a dry run moves nothing"

    body["dry_run"] = False
    body["brief"] = "Account switch."
    out = ctx.c.post("/api/canopy-sessions/transfer-all", data=body,
                     content_type="application/json").json()
    by = {x["session_key"]: x for x in out["results"]}
    assert by["one"]["status"] == by["two"]["status"] == "moved"
    assert by["one"]["handoff"]["capture_status"] == "pending"
    assert by["busy"]["status"] == "refused" and "executing" in by["busy"]["error"]
    for s in (a, b):
        assert RunnerBinding.objects.get(session=s).runner_id == ctx.laptop.id
    assert {d["session_key"] for d in _due(ctx)} == {"one", "two"}


def test_a_box_that_stopped_reporting_is_emptied_of_what_was_open_on_it(ctx):
    """The box most in need of emptying is the one that went away. What its last report
    named is still found by `?runner=` and moved; a task closed before it went quiet is not."""
    went = timezone.now() - dt.timedelta(hours=5)
    open_, closed, archived = (_session(ctx, "open"), _session(ctx, "closed-long-ago"),
                               _session(ctx, "archived"))
    Runner.objects.filter(pk=ctx.source.pk).update(last_heartbeat_at=went, sessions_reported_at=went)
    RunnerBinding.objects.filter(session__in=[open_, archived]).update(live_seen_at=went)
    RunnerBinding.objects.filter(session=closed).update(live_seen_at=went - dt.timedelta(days=2))
    Session.objects.filter(pk=archived.pk).update(status=Session.ARCHIVED)

    listed = ctx.c.get("/api/canopy-sessions/", {"runner": "haldimagi-mbp-cdp"}).json()
    assert {x["id"] for x in listed} == {str(open_.id)}
    assert ctx.c.get("/api/canopy-sessions/").json() == [], "the plain list still leaves a quiet box out"
    body = {"from_runner": "haldimagi-mbp-cdp", "to_runner": "jj-mbp-cdp", "dry_run": True}
    for dry, status in ((True, "would_move"), (False, "moved")):
        out = ctx.c.post("/api/canopy-sessions/transfer-all", data={**body, "dry_run": dry},
                         content_type="application/json").json()
        assert {x["session_key"]: x["status"] for x in out["results"]} == {"open": status}
    assert RunnerBinding.objects.get(session=open_).runner_id == ctx.laptop.id


def test_handoffs_route_reports_each_transfer(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    _upload(ctx, s.handoffs.get())
    (row,) = ctx.c.get(f"/api/canopy-sessions/{s.id}/handoffs").json()
    assert row["capture_status"] == "captured" and row["branch"] == "feature/x"
    assert row["skipped"][0]["path"] == ".env.local" and row["turn_id"]


# --- a session working right now is not moved ------------------------------

def test_a_session_the_engine_says_is_working_is_not_moved(ctx):
    """Typed straight into (the chat, /ide, emdash), a session runs Claude with no
    executing Turn at all; its runner's report is the only witness. A dry run
    must not offer such `running` sessions, including the one asking."""
    from apps.canopy_sessions import transcript_read

    s = _session(ctx, "live")
    # The report that carries the flag stamps `live_seen_at` with it.
    RunnerBinding.objects.filter(session=s).update(agent_status="working", live_seen_at=timezone.now())
    s.refresh_from_db()
    assert transcript_read.is_session_running(s.runner_binding)
    assert not Turn.objects.filter(chat_session=s).exists()

    with pytest.raises(RuntimeError, match="working right now"):
        session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    body = {"from_runner": "haldimagi-mbp-cdp", "to_runner": "jj-mbp-cdp"}
    for dry in (True, False):
        (row,) = ctx.c.post("/api/canopy-sessions/transfer-all", data={**body, "dry_run": dry},
                            content_type="application/json").json()["results"]
        assert row["status"] == "refused" and "working right now" in row["error"]
    assert RunnerBinding.objects.get(session=s).runner_id == ctx.source.id


def test_a_paused_box_mid_turn_is_still_busy_and_an_offline_one_is_not(ctx):
    s = _session(ctx, "live")
    RunnerBinding.objects.filter(session=s).update(agent_status="working")
    ctx.source.status = Runner.PAUSED  # a pause stops new work, not a turn under way
    ctx.source.save(update_fields=["status"])
    s.refresh_from_db()
    assert session_placement.busy_reason(s) == "the session is working right now — stop it first"
    # Offline: its last report describes a session nobody can still be driving.
    Runner.objects.filter(pk=ctx.source.pk).update(
        last_heartbeat_at=timezone.now() - dt.timedelta(hours=2))
    s = Session.objects.get(pk=s.pk)
    assert session_placement.busy_reason(s) == ""
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)


# --- the conversation travels as a recap ------------------------------------
# A box that cannot resume the old Claude session (a laptop, emdash) starts fresh.
# Session a4e1cbd7 moved cloud → laptop with only the git state: its agent guessed
# what the person's "PQ" meant and got it wrong. The prompt now carries the
# conversation from canopy-web's own copy.

def _say(s, index, role, text, **fields):
    return Message.objects.create(session=s, turn_index=index, role=role, plaintext=text, **fields)


def test_a_laptop_target_gets_the_conversation_as_a_recap(ctx):
    s = _session(ctx)
    _say(s, 200, Message.USER, "Can you look at the PQ numbers for the Kenya pilot?",
         author={"user_id": ctx.user.id, "name": "Jonathan"})
    _say(s, 264, Message.ASSISTANT, "PQ here means programme quality; the Kenya pilot scores 71.")
    _say(s, 328, Message.USER, "Good. Now compare PQ with last quarter.")
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    assert not h.want_transcript, "a laptop cannot resume: it needs the recap"
    p = handoff.settle(h).turn.prompt  # the source never packed: it settles without
    assert "the person sees it in canopy-web, you do not" in p
    assert "even though the chat history is showing it to you" not in p
    first, reply, second = (p.index("PQ numbers for the Kenya pilot"),
                            p.index("PQ here means programme quality"), p.index("compare PQ with last quarter"))
    assert first < reply < second, "oldest first"
    assert "--- Person (Jonathan), " in p and " UTC ---" in p and "--- Agent, " in p
    assert "--- end of recap ---" in p


def test_a_sensitive_conversation_is_never_recapped(ctx, monkeypatch):
    from apps.harness import sensitivity

    monkeypatch.setattr(sensitivity, "is_sensitive", lambda obj: True)
    s = _session(ctx)
    _say(s, 200, Message.USER, "the patient list for district 4")
    _b, turn = session_placement.transfer_session(session=s, placement=str(ctx.laptop.id),
                                                  user=ctx.user)
    assert "patient list" not in turn.prompt and "r64" not in turn.prompt
    assert "The conversation was NOT carried" in turn.prompt and "ask the person" in turn.prompt


def test_sealed_deleted_and_earlier_handoff_rows_do_not_leak(ctx):
    s = _session(ctx)
    _say(s, 200, Message.USER, "", sealed="cc1:ciphertext")
    _say(s, 201, Message.USER, "cc1:looks-like-an-envelope")
    _say(s, 202, Message.USER, "**This session has been transferred from a to b.**\n\nold brief")
    _say(s, 203, Message.USER, "the real question")
    recap = handoff.conversation_recap(s)
    assert "cc1:" not in recap and "old brief" not in recap and "the real question" in recap

    Session.objects.filter(pk=s.pk).update(content_deleted_at=timezone.now())
    s.refresh_from_db()
    recap = handoff.conversation_recap(s)
    assert "the real question" not in recap and "its words were deleted" in recap


def test_a_second_move_does_not_recap_the_first_moves_prompt(ctx):
    s = _session(ctx)
    _say(s, 200, Message.USER, "what is the status of the export audit")
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    first = handoff.settle(s.handoffs.get()).turn
    # The laptop ran the transfer turn: its prompt is now a USER row of the session.
    _say(s, 10_000, Message.USER, first.prompt)
    _say(s, 10_064, Message.ASSISTANT, "Restored; the audit is half done.")
    recap = handoff.conversation_recap(s)
    assert recap.count("what is the status of the export audit") == 1
    assert "What was said before the move" in recap and recap.count("--- end of recap ---") == 1


def test_the_recap_keeps_every_ask_and_drops_the_oldest_replies(ctx):
    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="long",
                               created_by=ctx.user)
    for n in range(30):
        _say(s, 2 * n, Message.USER, f"ASK-{n} " + "q" * 3_000)
        _say(s, 2 * n + 1, Message.ASSISTANT, f"REPLY-{n} " + "a" * 3_000)
    recap = handoff.conversation_recap(s)
    assert all(f"ASK-{n} " in recap for n in range(30)), "every message from the person"
    assert "REPLY-29 " in recap and "REPLY-0 " not in recap, "newest replies kept, oldest dropped"
    kept = sum(f"REPLY-{n} " in recap for n in range(30))
    assert f"[{30 - kept} earlier agent replies omitted to fit" in recap
    assert "[… cut: " in recap
    # The budget, plus the per-message headers.
    assert len(recap) < handoff.RECAP_BUDGET + 60 * 60


def test_the_recap_keeps_the_last_reply_whole(ctx):
    """What is left to do is at the end of the last reply."""
    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="last", created_by=ctx.user)
    _say(s, 0, Message.USER, "migrate it")
    _say(s, 1, Message.ASSISTANT, "EARLIER " + "a" * 4_000 + " EARLIER-END")
    _say(s, 2, Message.ASSISTANT, "LAST " + "b" * 4_300 + " STILL TO DO: drop the old table")
    recap = handoff.conversation_recap(s)
    assert "STILL TO DO: drop the old table" in recap
    assert "EARLIER " in recap and "EARLIER-END" not in recap


def test_the_recap_leaves_out_what_claude_code_loaded_itself(ctx):
    """A compaction summary or a skill's body is not something anyone said; a scheduled prompt or
    another session's message is what the agent was asked, and stays."""
    from apps.canopy_sessions.transcript_ingest import BLOCK_STRIDE

    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="compacted", created_by=ctx.user)

    def say(n, role, text, **flags):
        _say(s, n * BLOCK_STRIDE, role, text, content={"record": flags} if flags else {})

    say(0, Message.USER, "fix the export")
    say(1, Message.USER, "This session is being continued from a previous conversation. SUMMARY-FLAGGED",
        compact_summary=True)
    say(2, Message.USER, "SKILL-BODY-FLAGGED", meta=True, source_tool_use_id="tu_1")
    say(3, Message.USER, "COMMAND-BODY-FLAGGED", meta=True)
    say(4, Message.USER, "WAKE-UP check the build", meta=True, prompt_source="system")
    # Stored before runners kept the record's flags: told by shape and place.
    say(5, Message.USER, "This session is being continued from a previous conversation. SUMMARY-OLD")
    say(6, Message.USER, "<command-name>/ship</command-name>")
    say(7, Message.USER, "COMMAND-BODY-OLD")
    say(8, Message.USER, "and the import too")
    say(9, Message.ASSISTANT, "both done")
    recap = handoff.conversation_recap(s)
    for kept in ("fix the export", "WAKE-UP", "/ship", "and the import too", "both done"):
        assert kept in recap, kept
    assert recap.count("--- Automatic message, ") == 1, "the wake-up is not the person's"
    for loaded in ("SUMMARY", "SKILL-BODY", "COMMAND-BODY"):
        assert loaded not in recap, loaded


def test_a_huge_last_reply_stays_within_the_budget(ctx):
    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="huge", created_by=ctx.user)
    for n in range(10):
        _say(s, n, Message.USER, f"ASK-{n} " + "q" * 3_000)
    _say(s, 10, Message.ASSISTANT, "LAST " + "b" * 90_000)
    recap = handoff.conversation_recap(s)
    assert "LAST " in recap and all(f"ASK-{n} " in recap for n in range(10))
    assert len(recap) < handoff.RECAP_BUDGET + 60 * 20


def _moved(ctx, s, *, assurance):
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user,
                                       initiator=who.for_user(ctx.user, via="chat", assurance=assurance))
    return handoff.settle(s.handoffs.get()).turn


def test_the_call_the_recap_names_reads_what_it_cut_in_that_turn(ctx):
    """Made exactly as named, with the credential the moved turn's session holds."""
    from apps.harness import caller_tokens
    from tests.token_helpers import bearer_headers

    s = _session(ctx)
    whole = "EARLIER " + "a" * 4_000 + " EARLIER-END"
    _say(s, 200, Message.ASSISTANT, whole)
    _say(s, 264, Message.ASSISTANT, "done")
    turn = _moved(ctx, s, assurance="session")
    assert "EARLIER-END" not in turn.prompt
    session_id, before = re.search(r'list_messages\(session_id="([^"]+)", before=(\d+)\)', turn.prompt).groups()
    assert caller_tokens.is_caller_scoped(turn)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    r = Client().get(f"/api/canopy-sessions/{session_id}/messages?before={before}",
                     **bearer_headers(caller_tokens.mint(turn, scoped=True)))
    assert r.status_code == 200 and whole in [m["plaintext"] for m in r.json()["messages"]]


def test_no_call_is_named_to_a_turn_that_could_not_make_it(ctx):
    """An unproven asker's session gets no token; an agent's own login cannot open a person's chat with it."""
    s = _session(ctx)
    _say(s, 200, Message.ASSISTANT, "a" * 4_000)
    _say(s, 264, Message.ASSISTANT, "done")
    assert "list_messages" not in _moved(ctx, s, assurance="").prompt

    login = User.objects.create_user("hal", "hal@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(user=login, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ctx.ws, owner=ctx.user, user=login)
    chat = _session(ctx, task="agent-chat")
    Session.objects.filter(pk=chat.pk).update(agent=agent, project="")
    chat.refresh_from_db()
    _say(chat, 200, Message.ASSISTANT, "a" * 4_000)
    _say(chat, 264, Message.ASSISTANT, "done")
    asker = who.for_user(ctx.user, via="chat", assurance="session")
    assert "cut: " in handoff.conversation_recap(chat, initiator=asker)
    assert "list_messages" not in handoff.conversation_recap(chat, initiator=asker)
    # Its own work, which nobody started, it can.
    Session.objects.filter(pk=chat.pk).update(created_by=None, origin=Session.ORIGIN_RUNNER)
    chat.refresh_from_db()
    assert "list_messages" in handoff.conversation_recap(chat, initiator=asker)


def test_a_short_conversation_is_recapped_whole(ctx):
    s = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="short",
                               created_by=ctx.user)
    _say(s, 0, Message.USER, "hello")
    _say(s, 1, Message.ASSISTANT, "hi")
    recap = handoff.conversation_recap(s)
    assert "omitted" not in recap and "cut:" not in recap and "hello" in recap and "hi" in recap
    empty = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="empty",
                                   created_by=ctx.user)
    assert "No conversation came with you" in handoff.conversation_recap(empty)


# --- a session that comes back into the task it left ------------------------

def _kept(ctx, s):
    """Move `s` off the source and leave its task KEPT (the restore did not match)."""
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = _upload(ctx, s.handoffs.get())
    handoff.record_restore(h, {"ok": False, "restored": True, "mismatch": [{"what": "git status"}]})
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT
    return h


def _back_into(ctx, s, task="export-audit"):
    """The session moves back to the source and is restored into the SAME task."""
    RunnerBinding.objects.filter(session=s).update(session_key="laptop-task")
    session_placement.transfer_session(session=s, placement=str(ctx.source.id), user=ctx.user)
    RunnerBinding.objects.filter(session=s).update(runner=ctx.source, session_key=task,
                                                   emdash_project="canopy-web")


def test_moving_away_and_back_settles_the_earlier_kept_task(ctx):
    from apps.canopy_sessions import alerts_handoff, runner_leave

    s = _session(ctx)
    h = _kept(ctx, s)
    assert runner_leave.owes(ctx.source)[1], "a kept task holds the box"
    _back_into(ctx, s)

    # Nothing is owed for the live conversation's own task, at once and once settled.
    assert runner_leave.owes(ctx.source) == (0, [])
    assert [r for r in alerts_handoff.reconcile(timezone.now())
            if r.subject_key == f"handoff:{h.id}"] == []
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.SUPERSEDED and not h.close_forced
    assert all(d["id"] != str(h.id) for d in _due(ctx)), "the runner is never asked to close it"


def test_close_it_anyway_is_refused_for_a_live_task(ctx):
    from apps.canopy_sessions import alerts_handoff

    s = _session(ctx)
    h = _kept(ctx, s)
    (raised,) = alerts_handoff.reconcile(timezone.now())
    alert = SimpleNamespace(subject_key=raised.subject_key)
    _back_into(ctx, s)
    with pytest.raises(ValueError, match="live session"):
        alerts_handoff.perform(alert, ctx.user, "close")
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.SUPERSEDED and not h.close_forced
    assert all(d["id"] != str(h.id) for d in _due(ctx))


def test_a_forced_close_is_never_sent_while_a_binding_points_at_the_task(ctx):
    s = _session(ctx)
    h = _kept(ctx, s)
    # Forced before anything settled it, then another session is filed on that task.
    SessionHandoff.objects.filter(pk=h.pk).update(close_status=SessionHandoff.PENDING,
                                                  close_forced=True)
    other = Session.objects.create(workspace=ctx.ws, project="canopy-web", title="other",
                                   created_by=ctx.user)
    RunnerBinding.objects.create(session=other, runner=ctx.source, session_key="export-audit",
                                 emdash_project="canopy-web", thread_key=str(other.id))
    assert _due(ctx) == []


def test_a_later_move_out_of_the_same_task_carries_its_close(ctx):
    s = _session(ctx)
    h = _kept(ctx, s)
    _back_into(ctx, s)
    session_placement.transfer_session(session=s, placement=str(ctx.cloud.id), user=ctx.user)
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.SUPERSEDED
    later = s.handoffs.filter(source_runner=ctx.source).exclude(pk=h.pk).get()
    assert later.close_status == SessionHandoff.PENDING and later.source_session_key == "export-audit"


def test_a_kept_task_the_session_did_not_come_back_into_still_holds_the_box(ctx):
    from apps.canopy_sessions import alerts_handoff, runner_leave

    s = _session(ctx)
    h = _kept(ctx, s)
    _back_into(ctx, s, task="a-new-task")
    assert len(runner_leave.owes(ctx.source)[1]) == 1
    assert [r.subject_key for r in alerts_handoff.reconcile(timezone.now())] == [f"handoff:{h.id}"]
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT


def test_a_cloud_box_closes_by_session_so_coming_back_under_a_new_key_is_live(ctx):
    """A cloud runner's close sets aside the SESSION's worktree, whatever its key: a
    session back on that box is live there, and "close it anyway" would hit it."""
    from apps.canopy_sessions import alerts_handoff, runner_leave

    s = _session(ctx, runner=ctx.cloud)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    handoff.record_capture(h, ok=False, manifest=None, error="not a git worktree")
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT
    (raised,) = alerts_handoff.reconcile(timezone.now())
    alert = SimpleNamespace(subject_key=raised.subject_key)
    RunnerBinding.objects.filter(session=s).update(runner=ctx.cloud, session_key="new-claude-id")
    with pytest.raises(ValueError, match="live session"):
        alerts_handoff.perform(alert, ctx.user, "close")
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.SUPERSEDED
    assert runner_leave.owes(ctx.cloud) == (0, [])
    assert _due(ctx, ctx.cloud) == []


@pytest.mark.parametrize(("manifest", "left"), [({"head": "a" * 40, "skipped": []}, SessionHandoff.PENDING),
                                                ({"local_commits": 1, "skipped": []}, SessionHandoff.KEPT)])
def test_a_kept_task_packed_since_with_nothing_of_its_own_is_closed(ctx, manifest, left):
    """Ten tasks stayed "kept" with a pack that had nothing in it, and held their machine for a day."""
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.cloud.id), user=ctx.user)
    h = s.handoffs.get()
    SessionHandoff.objects.filter(pk=h.pk).update(
        capture_status=SessionHandoff.CAPTURED, close_status=SessionHandoff.KEPT, close_error="too big",
        restore_status="", manifest=manifest, settled_at=timezone.now())
    HandoffArchive.objects.create(handoff=h, data=b"x")
    assert [(d["capture"], d["close"]) for d in _due(ctx)] == ([(False, True)] if left == SessionHandoff.PENDING else [])
    h.refresh_from_db()
    assert h.close_status == left


def test_a_plain_folder_snapshot_is_described_as_files_not_a_branch():
    text = handoff.describe_work({
        "kind": "folder", "files": {"drafts/a.md": {}, ".state.json": {}},
        "skipped": [{"path": ".env", "why": "its name says it holds a secret"}]})
    assert "plain folder" in text and "`drafts/a.md`" in text and "`.state.json`" in text
    assert "Branch" not in text and "`.env`" in text
    # The agent's first command finds the report beside the files, or in the git dir.
    assert ".canopy-handoff.json" in handoff.WAIT_COMMAND
    assert "--absolute-git-dir" in handoff.WAIT_COMMAND
    # It waits up to 180 s, so the prompt says to raise the Bash timeout past the sleep-cap.
    assert "seq 180" in handoff.WAIT_COMMAND and "200000" in handoff.WAIT_TIMEOUT_NOTE


CLONE = {"path": "/tmp/s/canopy", "name": "canopy", "member": "clones/0.tar.gz", "repo": "github.com/o/canopy",
         "branch": "fix", "local_commits": 3, "staged_files": [], "unstaged_files": ["a.py"],
         "untracked_files": [], "skipped": [], "branches": ["side"]}
LEFT = {"path": "/tmp/s/huge", "repo": "github.com/o/huge", "why": "its work is 40 MB packed"}


def test_the_session_s_clones_are_described_and_counted_as_its_work():
    m = _manifest(**CLEAN, clones=[CLONE], clones_left=[LEFT], clones_clean=[{"path": "/tmp/s/ref"}])
    text = handoff.describe_work(m)
    assert "`/tmp/s/canopy`" in text and "3 unpushed commit(s)" in text and "`side`" in text
    assert "`.canopy-clones/canopy`" in text and "**LEFT BEHIND:** the clone `/tmp/s/huge`" in text
    assert "`/tmp/s/ref`" in text
    assert handoff.own_work({"clones": [CLONE]}) and handoff.own_work({"clones_left": [LEFT]})
    assert not handoff.own_work({"clones": [], "clones_left": [], "clones_clean": [{"path": "x"}],
                                 "clones_tests": [{"path": "x", "why": "too big"}]})
    assert "go with the old machine: `/tmp/t/big`" in "\n".join(
        handoff._describe_clones({"clones_tests": [{"path": "/tmp/t/big", "why": "too big"}]}))


def _captured(ctx, **over):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    return _upload(ctx, s.handoffs.get(), manifest=_manifest(**{**CLEAN, **over}))


def test_a_restore_that_left_a_clone_behind_keeps_the_source_open(ctx):
    h = _captured(ctx, clones_left=[LEFT])
    h = handoff.record_restore(h, {"ok": False, "restored": True, "clones_left": [LEFT], "mismatch": [
        {"what": "clones whose work was left behind", "paths": [LEFT["path"]]}]})
    assert (h.restore_status, h.close_status) == (SessionHandoff.MISMATCH, SessionHandoff.KEPT)
    assert LEFT["path"] in h.close_error and _due(ctx) == []


def test_an_older_runner_that_ignores_the_clones_does_not_count_as_a_restore(ctx):
    h = handoff.record_restore(_captured(ctx, clones=[CLONE]), {"ok": True, "restored": True, "mismatch": []})
    assert h.restore_status == SessionHandoff.MISMATCH and h.close_status == SessionHandoff.KEPT
    assert "too old" in h.close_error


def test_a_late_pack_that_left_a_clone_behind_keeps_the_source_open(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.laptop.id), user=ctx.user)
    h = s.handoffs.get()
    SessionHandoff.objects.filter(pk=h.pk).update(settled_at=timezone.now(),
                                                  capture_status=SessionHandoff.TIMED_OUT)
    h = _upload(ctx, h, manifest=_manifest(**CLEAN, clones_left=[LEFT]))
    assert h.close_status == SessionHandoff.KEPT and _due(ctx) == []
    assert f"{LEFT['why']}: {LEFT['path']}" in h.close_error


# --- clones a move could not put in go in at the chat's next turn ------------

MISSED = "/home/x/secret-plan"


def _missing_a_clone(ctx, runner=None, clones=(MISSED,), **manifest):
    """A move whose target restored everything but its clones: the source is KEPT."""
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str((runner or ctx.cloud).id), user=ctx.user)
    rows = [{"path": p, "name": p.rsplit("/", 1)[-1], "local_commits": 1, "unstaged_files": ["a.py", "b.py"]}
            for p in clones]
    h = _upload(ctx, s.handoffs.get(), manifest=_manifest(clones=rows, **manifest))
    handoff.record_restore(h, {"ok": False, "restored": True, "branch": "feature/x",
                               "clones": [{"path": p, "ok": False, "error": "something is already there"} for p in clones],
                               "mismatch": [{"what": f"the clone {p}", "why": "something is already there"}
                                            for p in clones]})
    h.refresh_from_db()
    assert h.close_status == SessionHandoff.KEPT
    return s, h


def _late_report(ctx, h, *rows, runner=None):
    r = ctx.c.post(f"/api/harness/runners/{(runner or ctx.cloud).id}/handoffs/{h.id}/restored",
                   data={"report": {"late_clones": True, "ok": True, "clones": list(rows)}},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    h.refresh_from_db()
    return h


def _offered(s, **turn):
    return handoff.late_clones_for(SimpleNamespace(**{"chat_session_id": s.pk, "capability": "", "idempotency_key": "", **turn}))


def _alerts(later=dt.timedelta()):
    from apps.canopy_sessions import alerts_handoff

    return alerts_handoff.reconcile(timezone.now() + later)


def test_a_missing_clone_rides_the_chats_next_turn_and_nobody_is_asked(ctx):
    s, h = _missing_a_clone(ctx)
    assert _alerts() == [], "it settles itself"
    Turn.objects.filter(chat_session=s).update(status=Turn.DONE)
    Turn.objects.create(chat_session=s, workspace=ctx.ws, prompt="hi", idempotency_key="next", pinned_runner=ctx.cloud)
    r = ctx.c.post(f"/api/harness/runners/{ctx.cloud.id}/claim")
    assert r.status_code == 200, r.content
    assert r.json()["late_clones"] == [{"handoff": str(h.id), "paths": [MISSED], "tries": 1}]

    h = _late_report(ctx, h, {"path": MISSED, "ok": True, "to": "/w/.canopy-clones/secret-plan-2"})
    assert (h.restore_status, h.close_status) == (SessionHandoff.RESTORED, SessionHandoff.PENDING)
    (due,) = _due(ctx)
    assert due["close"], "every clone is in: the source closes its copy"
    assert _offered(s) == [] and _alerts() == []


@pytest.mark.parametrize("rows", [
    [],                                                             # says ok, names nothing
    [{"path": "/some/other", "ok": True}],                          # another clone
    [{"path": MISSED, "ok": True}],                                  # one of the two
    [{"path": MISSED, "ok": True}, {"path": "/home/x/b", "ok": "yes"}],
])
def test_the_old_copy_never_closes_while_a_clone_is_unaccounted_for(ctx, rows):
    """The report's own `ok` is true in every case: it is not what is believed."""
    _, h = _missing_a_clone(ctx, clones=(MISSED, "/home/x/b"))
    h = _late_report(ctx, h, *rows)
    assert h.close_status == SessionHandoff.KEPT and h.restore_status == SessionHandoff.MISMATCH
    assert _due(ctx) == []


def test_only_what_is_still_missing_is_tried_again(ctx):
    s, h = _missing_a_clone(ctx, clones=(MISSED, "/home/x/b"))
    h = _late_report(ctx, h, {"path": MISSED, "ok": True})
    assert _offered(s) == [{"handoff": h.pk, "paths": ["/home/x/b"], "tries": 1}]
    h = _late_report(ctx, h, {"path": "/home/x/b", "ok": True})
    assert h.close_status == SessionHandoff.PENDING


def test_after_its_tries_a_person_is_asked_and_told_how_much_is_at_stake(ctx):
    s, h = _missing_a_clone(ctx)
    for _ in range(handoff.LATE_CLONE_TRIES):
        assert _offered(s) and _alerts() == []
        h = _late_report(ctx, h, {"path": MISSED, "ok": False, "error": "no such commit"})
    assert _offered(s) == [] and h.close_status == SessionHandoff.KEPT
    (raised,) = _alerts()
    assert "1 saved change and 2 files still being edited not yet on GitHub" in raised.body
    assert "secret-plan" not in raised.body
    h = _late_report(ctx, h, {"path": MISSED, "ok": True})
    assert h.close_status == SessionHandoff.KEPT, "a report nobody asked for closes nothing"


def test_a_chat_nobody_writes_in_is_raised_before_it_is_history(ctx):
    _, h = _missing_a_clone(ctx)
    (raised,) = _alerts(dt.timedelta(days=11))
    assert "The next message you send in that chat brings it" in raised.body


def test_a_machine_that_is_leaving_says_so_once_canopy_had_its_time(ctx):
    from apps.harness.models import RunnerLeave

    _missing_a_clone(ctx)
    RunnerLeave.objects.create(runner=ctx.source)
    assert _alerts() == [], "canopy fetches it first"
    (raised,) = _alerts(handoff.FETCH_WITHIN)
    assert "The next message you send in that chat brings it" in raised.body


def _fetching(s):
    return Turn.objects.filter(chat_session=s, idempotency_key__startswith="late-clones:")


def _leaving_with_a_clone(ctx, *, closed=True):
    from apps.harness.models import RunnerLeave

    s, h = _missing_a_clone(ctx)
    Turn.objects.filter(chat_session=s).update(status=Turn.DONE)
    if closed:
        Session.objects.filter(pk=s.pk).update(status=Session.ARCHIVED)
    assert handoff.fetch_late_clones() == 0, "nobody waits for it yet"
    RunnerLeave.objects.create(runner=ctx.source)
    return s, h


def test_a_leaving_machine_fetches_a_finished_chats_clones_and_the_chat_is_closed_again(ctx):
    s, h = _leaving_with_a_clone(ctx)
    handoff.settle_overdue()
    handoff.settle_overdue()
    assert _alerts() == [], "nobody is asked while it is being fetched"
    turn = _fetching(s).get()
    s.refresh_from_db()
    assert s.status == Session.ACTIVE and _offered(s) == [{"handoff": h.pk, "paths": [MISSED], "tries": 1}]

    h = _late_report(ctx, h, {"path": MISSED, "ok": True})
    assert h.close_status == SessionHandoff.PENDING, "the machine is free to go"
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    handoff.settle_overdue()
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED and handoff.OPENED_FOR_CLONES_KEY not in s.metadata


def test_a_chat_is_sent_one_message_about_late_code_and_all_tries_ride_on_it(ctx):
    s, h = _leaving_with_a_clone(ctx)
    handoff.fetch_late_clones()
    turn = _fetching(s).get()
    line, _, told = turn.prompt.removeprefix(f"{handoff.MOVE_MARK}\n").partition("\n\n")
    assert PurePosixPath(MISSED).name in line and "coming across" not in line, "no outcome it can't know"
    assert MISSED in told
    for left in range(handoff.LATE_CLONE_TRIES, 0, -1):
        assert _offered(s, idempotency_key=turn.idempotency_key) == [
            {"handoff": h.pk, "paths": [MISSED], "tries": left}]
        handoff.fetch_late_clones()
        assert _alerts() == []
        h = _late_report(ctx, h, {"path": MISSED, "ok": False, "error": "no such commit"})
    _fetching(s).update(status=Turn.DONE)
    handoff.fetch_late_clones()
    assert _fetching(s).count() == 1 and len(_alerts()) == 1


def test_a_fetch_that_never_reported_asks_a_person_and_not_the_chat_again(ctx):
    s, h = _leaving_with_a_clone(ctx)
    handoff.fetch_late_clones()
    _fetching(s).update(status=Turn.LOST)
    handoff.fetch_late_clones()
    assert _fetching(s).count() == 1 and len(_alerts()) == 1
    assert _offered(s), "the next message in the chat still brings it"


@pytest.mark.parametrize("ended", [Turn.DONE, Turn.LOST])
def test_a_fetch_that_ended_with_tries_left_never_costs_the_code(ctx, ended):
    """A runner on older code tries once a turn, and one can stop half way: the tries left still bring it."""
    s, h = _leaving_with_a_clone(ctx)
    handoff.fetch_late_clones()
    h = _late_report(ctx, h, {"path": MISSED, "ok": False, "error": "no such commit"})
    _fetching(s).update(status=ended)
    assert handoff.fetch_late_clones() == 1 and _alerts() == []
    second = _fetching(s).order_by("-created_at").first()
    assert _offered(s, idempotency_key=second.idempotency_key)[0]["tries"] == handoff.LATE_CLONE_TRIES - 1
    h = _late_report(ctx, h, {"path": MISSED, "ok": True})
    assert h.close_status == SessionHandoff.PENDING


def test_a_chat_someone_wrote_in_since_stays_open(ctx):
    s, _ = _leaving_with_a_clone(ctx)
    handoff.fetch_late_clones()
    _fetching(s).update(status=Turn.DONE)
    Turn.objects.create(chat_session=s, workspace=ctx.ws, prompt="hi", idempotency_key="later", status=Turn.DONE)
    handoff.fetch_late_clones()
    s.refresh_from_db()
    assert s.status == Session.ACTIVE and handoff.OPENED_FOR_CLONES_KEY not in s.metadata


def test_a_quiet_move_that_left_a_clone_behind_keeps_the_source_open(ctx):
    s = _session(ctx)
    session_placement.transfer_session(session=s, placement=str(ctx.cloud.id), user=ctx.user)
    SessionHandoff.objects.filter(session=s).update(quiet=True)
    h = _upload(ctx, s.handoffs.get(), manifest=_manifest(**CLEAN, clones_left=[LEFT]))
    assert h.parked and h.close_status == SessionHandoff.KEPT and LEFT["path"] in h.close_error
    assert _due(ctx) == []


def test_what_is_not_only_clones_in_the_snapshot_is_still_a_persons_call(ctx):
    s, h = _missing_a_clone(ctx, clones_left=[{"path": "/home/x/big", "why": "too big"}])
    assert _offered(s) == [] and len(_alerts()) == 1
    SessionHandoff.objects.filter(pk=h.pk).update(manifest={**h.manifest, "clones_left": []})
    assert _offered(s) and _offered(s, capability="visitor") == [] and _offered(s, chat_session_id=None) == []
    for change in ({"restored": False}, {"error": "x"},
                   {"mismatch": [*h.restore_report["mismatch"], {"what": "git status"}]}):
        SessionHandoff.objects.filter(pk=h.pk).update(restore_report={**h.restore_report, **change})
        assert _offered(s) == [], change
    SessionHandoff.objects.filter(pk=h.pk).update(restore_report=h.restore_report)
    HandoffArchive.objects.filter(handoff=h).delete()
    assert _offered(s) == [] and len(_alerts()) == 1, "nothing left to put in"


def test_a_chat_on_a_laptop_is_asked_about_at_once(ctx):
    s, _ = _missing_a_clone(ctx, runner=ctx.laptop)
    assert _offered(s) == [] and len(_alerts()) == 1


def test_close_it_anyway_wins_over_a_late_report(ctx):
    from apps.canopy_sessions import alerts_handoff

    s, h = _missing_a_clone(ctx)
    alerts_handoff.perform(SimpleNamespace(subject_key=f"handoff:{h.pk}"), ctx.user, "close")
    assert _offered(s) == []
    h = _late_report(ctx, h, {"path": MISSED, "ok": False})
    assert h.close_forced and h.close_status == SessionHandoff.PENDING


def test_the_line_about_late_code_is_not_the_persons_words():
    from apps.canopy_sessions import authorship

    note = ("[canopy] Code from before this chat moved computers has arrived: /a is now at /b. "
            "It was not here until now. Nothing else in your folder changed.")
    files = "The user attached the following file. Read it with the Read tool before replying:\n- /x.png"
    assert authorship.as_sent(f"hello\n\n{note}") == "hello"
    assert authorship.as_sent(f"hello\n\n{note}\n\n{files}").strip() == "hello"
    assert authorship.as_shown(f"hello\n\n{note}\n\n{files}") == f"hello\n\n{files}"
    assert authorship.as_shown(f"what is this? {note} please") == f"what is this? {note} please"
    assert authorship.as_sent("hello\n\n[canopy] is a word") == "hello\n\n[canopy] is a word"


@pytest.mark.parametrize("report, said", [
    ({"error": "could not download the snapshot"}, "could not download the snapshot"),
    ({"mismatch": [{"what": "the clone /x", "why": "no repo"}, {"what": "diff"}]}, "the clone /x: no repo; diff"),
    ({"mismatch": [{"what": "scratch files", "files": ["a", "b"]}]}, "scratch files: a, b"),
    ({"mismatch": [{"what": "the clone /x", "why": [{"what": "HEAD"}]}]}, "the clone /x"),
    ({"mismatch": "git status differs"}, "git status differs"),
    ({}, "it did not say what")])
def test_why_a_copy_was_kept_is_said_in_words(report, said):
    assert handoff._missing_said(report) == said
