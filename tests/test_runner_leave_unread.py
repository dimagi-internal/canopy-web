"""Emptying a box moves every session on it, the ones its administrator cannot read
included (`runner_leave._authority`).

Such a move shows the mover nothing of the session, stays inside the session's own
organisation, runs on as the session's own person, is recorded as the mover's, and
tells the session's person. A plain transfer by someone who cannot read the session,
and a sensitive conversation, are still refused.
"""
from __future__ import annotations

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.canopy_sessions import access, lifecycle, runner_leave
from apps.canopy_sessions.models import RunnerBinding, Session, SessionHandoff, TransferRequest
from apps.events.models import Event
from apps.harness import runner_requirements as rr
from apps.harness.models import Runner, RunnerEnrollment, RunnerFlag
from apps.harness.routing import runner_tenant_slugs
from apps.workspaces.models import Workspace, WorkspaceMembership

from .fixtures.runner_leave import CAPS, _bound_to, _runner, ctx  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = (ctx,)  # the shared fixture (tests/fixtures/)

SECRET_TITLE = "Eva's private plan for the board"
SECRET_PROMPT = "the exact words she typed"


@pytest.fixture
def theirs(ctx):
    """A member's private session on the leaving box: its administrator cannot read it."""
    eg = User.objects.create_user("eg", "eg@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=eg, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    s = Session.objects.create(workspace=ctx.ws, title=SECRET_TITLE, created_by=eg)
    RunnerBinding.objects.create(session=s, runner=ctx.old, session_key="their-task", host="cloud-old",
                                 transcript_id="t-theirs", thread_key=str(s.id))
    assert not access.can_read(ctx.user, s)  # the premise
    ctx.eg, ctx.theirs = eg, s
    return s


def _leave(ctx, to=None):
    to = ctx.new if to is None else to
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data={"to_runner": to.name},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    return r.json()


def test_an_administrator_who_cannot_read_a_session_moves_it_emptying_their_box(ctx, theirs):
    out = _leave(ctx)
    assert (out["moved"], out["refused"]) == (1, 0), out["sessions"]
    assert _bound_to(theirs) == ctx.new.id
    # Its next turn runs as its own person, never as the one who moved it.
    h = SessionHandoff.objects.get(session=theirs)
    assert h.requested_by_id == ctx.eg.pk
    assert (h.initiator or {}).get("user_id") == ctx.eg.pk


def test_the_answer_shows_the_mover_nothing_of_the_session(ctx, theirs):
    theirs.metadata = {"note": SECRET_PROMPT}
    theirs.save(update_fields=["metadata"])
    body = json.dumps(_leave(ctx)) + ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").content.decode()
    body += ctx.c.get("/api/canopy-sessions/transfer-requests?status=all").content.decode()
    assert SECRET_TITLE not in body and SECRET_PROMPT not in body
    row = ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").json()["sessions"][0]
    assert row["state"] == "moved" and row["title"] == "" and row["workspace"] == ""
    # No brief of it is kept where the mover can list it.
    req = TransferRequest.objects.get(session=theirs)
    assert req.brief == ""


def test_the_move_is_recorded_as_the_movers_and_its_person_is_told(ctx, theirs):
    _leave(ctx)
    req = TransferRequest.objects.get(session=theirs)
    assert req.mover_cannot_read and req.requested_by_id == ctx.user.pk
    assert req.status == TransferRequest.APPROVED and "emptying cloud-old" in req.note
    moved = Event.objects.get(source=lifecycle.SOURCE, kind=lifecycle.TRANSFERRED)
    assert moved.payload["reason"] == "emptying cloud-old"
    assert moved.payload["actor"] == {"kind": "user", "user_id": ctx.user.pk, "email": "jj@dimagi.com"}

    c = Client()
    c.force_login(ctx.eg)
    items = [i for g in ("now", "quiet") for i in c.get("/api/me/attention/").json()[g]
             if i["kind"] == "session_moved"]
    assert len(items) == 1
    assert items[0]["title"] == ("Your session was moved to cloud-new because cloud-old is being "
                                 "retired by jj@dimagi.com.")
    assert items[0]["target"] == {"session": str(theirs.pk)}
    # The mover is told nothing of it on their own list.
    mine = ctx.c.get("/api/me/attention/").json()
    assert not [i for g in ("now", "quiet") for i in mine[g] if i["kind"] == "session_moved"]


def test_a_plain_transfer_by_someone_who_cannot_read_it_is_still_refused(ctx, theirs):
    r = ctx.c.post(f"/api/canopy-sessions/{theirs.id}/transfer", data={"runner": str(ctx.new.id)},
                   content_type="application/json")
    assert r.status_code in (403, 404), r.content
    assert _bound_to(theirs) == ctx.old.id and not TransferRequest.objects.exists()


def test_a_target_outside_the_sessions_organisation_is_refused(ctx, theirs):
    other = Workspace.objects.create(slug="family", display_name="Family", created_by=ctx.user)
    WorkspaceMembership.objects.create(user=ctx.user, workspace=other, role=WorkspaceMembership.OWNER)
    elsewhere = _runner("family-box", ctx.user, other)
    # It serves only its own tree, though its owner is in both.
    RunnerEnrollment.objects.filter(runner=elsewhere).exclude(workspace=other).delete()
    assert ctx.ws.slug not in runner_tenant_slugs(elsewhere)
    out = _leave(ctx, to=elsewhere)
    assert (out["moved"], out["refused"]) == (0, 1)
    assert "organisation" in out["sessions"][0]["why"]
    assert _bound_to(theirs) == ctx.old.id


def test_a_sensitive_conversation_still_moves_only_with_someone_who_may_read_it(ctx, theirs):
    for box in (ctx.old, ctx.new):  # both boxes may hold it: only the reading is in the way
        RunnerFlag.objects.create(runner=box, flag=rr.SENSITIVE_DATA, declared_by=ctx.user)
        Runner.objects.filter(pk=box.pk).update(capabilities={**CAPS, rr.DATA_MODE_KEY: rr.SENSITIVE_DATA})
    theirs.metadata = {rr.METADATA_KEY: [rr.SENSITIVE_DATA]}
    theirs.save(update_fields=["metadata"])
    out = _leave(ctx)
    assert (out["moved"], out["refused"]) == (0, 1)
    assert "sensitive" in out["sessions"][0]["why"]
    assert _bound_to(theirs) == ctx.old.id


def test_someone_who_does_not_administer_the_box_cannot_empty_it_of_what_they_cannot_read(ctx, theirs):
    # The leave's starter stops administering the box after starting it.
    leave = runner_leave.start(runner=ctx.old, to_runner=ctx.new, user=ctx.user)
    stranger = User.objects.create_user("x", "x@dimagi.com", "pw")
    leave.started_by = stranger
    leave.save(update_fields=["started_by"])
    authority, why = runner_leave._authority(leave, theirs)
    assert authority == "" and "do not administer cloud-old" in why
