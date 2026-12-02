"""`can_transfer` on a session row is the server's own `access.may_move`.

The Sessions list shows Transfer by it, not by a workspace role: anyone who may
WRITE in a session may move it, so an editor who is not a workspace admin moves
their own session from the list. `access.movable_ids` is the page-at-once read;
it is held here to `may_move`, row by row, and the list's field to both.
"""
from __future__ import annotations

import itertools

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import access
from apps.canopy_sessions.models import RunnerBinding, Session, SessionParticipant
from apps.harness.models import Runner, RunnerAdmin
from apps.workspaces.models import Workspace, WorkspaceMembership as M

pytestmark = pytest.mark.django_db


def _user(name):
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw")


def _world():
    owner, editor, boxadmin, reader = (_user(n) for n in ("owner", "editor", "boxadmin", "reader"))
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=owner)
    M.objects.create(user=owner, workspace=ws, role=M.OWNER)
    for u in (editor, boxadmin, reader):
        M.objects.create(user=u, workspace=ws, role=M.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)
    box = Runner.objects.create(name="cloud-ec2-live", kind=Runner.CLOUD, host="cloud-1", owner=owner,
                                workspace=ws, status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    RunnerAdmin.objects.create(runner=box, user=boxadmin)

    def session(*, by=None, origin=Session.ORIGIN_WEB, on=box, **kw):
        s = Session.objects.create(workspace=ws, agent=agent, created_by=by, origin=origin, title="t", **kw)
        RunnerBinding.objects.create(session=s, runner=on, host=on.host if on else "",
                                     session_key=str(s.pk), live_seen_at=timezone.now())
        return s

    return (owner, editor, boxadmin, reader), [
        session(by=editor),                                 # the editor's own chat
        session(by=owner),                                  # the owner's chat, editor in it as editor
        session(by=owner),                                  # the owner's chat, reader in it as viewer
        session(origin=Session.ORIGIN_RUNNER),              # discovered on the box
        session(by=owner, on=None),                         # unbound
        session(by=editor, content_deleted_at=timezone.now()),  # words deleted
    ]


def test_the_bulk_read_matches_may_move_for_every_leg():
    people, sessions = _world()
    owner, editor, boxadmin, reader = people
    SessionParticipant.objects.create(session=sessions[1], user=editor, role=SessionParticipant.EDITOR)
    SessionParticipant.objects.create(session=sessions[2], user=reader, role=SessionParticipant.VIEWER)
    rows = list(Session.objects.filter(pk__in=[s.pk for s in sessions])
                .select_related("agent", "runner_binding__runner"))
    for user, s in itertools.product(people, rows):
        assert (s.pk in access.movable_ids(user, rows)) == access.may_move(user, s), (
            user.username, sessions.index(s))


def test_a_writer_who_is_not_an_operator_may_move_their_session():
    (owner, editor, _boxadmin, reader), sessions = _world()
    SessionParticipant.objects.create(session=sessions[2], user=reader, role=SessionParticipant.VIEWER)
    c = Client()
    c.force_login(editor)
    rows = {r["id"]: r for r in c.get("/api/canopy-sessions/").json()}
    # An EDITOR of the workspace, not an admin of it, may move the session they started.
    assert rows[str(sessions[0].pk)]["can_transfer"] is True
    # The detail read says the same.
    assert c.get(f"/api/canopy-sessions/{sessions[0].pk}").json()["can_transfer"] is True

    # A viewer of someone else's chat may read it but not move it.
    c.force_login(reader)
    rows = {r["id"]: r for r in c.get("/api/canopy-sessions/").json()}
    assert rows[str(sessions[2].pk)]["can_transfer"] is False


def test_a_lifecycle_response_says_who_may_move_it():
    """A write that answers with the session (create, rename, notify, archive)
    answers for its caller, as the detail read does: the editor who just
    started or renamed a chat sees it is theirs to move."""
    (_owner, editor, _boxadmin, _reader), sessions = _world()
    c = Client()
    c.force_login(editor)
    created = c.post("/api/canopy-sessions/", {"agent_slug": "hal"}, content_type="application/json")
    assert created.status_code == 200, created.content
    assert created.json()["can_transfer"] is True
    assert created.json()["started_by_you"] is True
    own = sessions[0]
    renamed = c.put(f"/api/canopy-sessions/{own.pk}/title", {"title": "mine"},
                    content_type="application/json")
    assert renamed.status_code == 200, renamed.content
    assert renamed.json()["can_transfer"] is True
    notify = c.put(f"/api/canopy-sessions/{own.pk}/notify", {"every_completion": True},
                   content_type="application/json")
    assert notify.json()["can_transfer"] is True
    assert c.post(f"/api/canopy-sessions/{own.pk}/archive").json()["can_transfer"] is True


def test_the_list_reads_who_may_move_once_per_page():
    """`can_transfer` on a list page is read once for the page (`mark_transferable`):
    more sessions, on more boxes the viewer administers, add no query."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    (owner, _editor, boxadmin, _reader), sessions = _world()
    ws, agent = sessions[0].workspace, sessions[0].agent

    def add(i):
        box = Runner.objects.create(name=f"box-{i}", kind=Runner.CLOUD, host=f"c-{i}", owner=owner,
                                    workspace=ws, status=Runner.ONLINE, last_heartbeat_at=timezone.now())
        RunnerAdmin.objects.create(runner=box, user=boxadmin)
        s = Session.objects.create(workspace=ws, agent=agent, created_by=boxadmin,
                                   origin=Session.ORIGIN_WEB, title=f"s{i}")
        RunnerBinding.objects.create(session=s, runner=box, host=box.host, session_key=str(s.pk),
                                     live_seen_at=timezone.now())

    c = Client()
    c.force_login(boxadmin)
    url = "/api/canopy-sessions/?state=all"
    add(0)
    assert c.get(url).status_code == 200  # warm the login session
    with CaptureQueriesContext(connection) as few:
        rows = c.get(url).json()
    for i in range(1, 8):
        add(i)
    with CaptureQueriesContext(connection) as many:
        more = c.get(url).json()
    assert len(more) == len(rows) + 7
    assert all(r["can_transfer"] for r in more if r["title"].startswith("s"))
    assert len(many.captured_queries) == len(few.captured_queries), (
        len(few.captured_queries), len(many.captured_queries))
