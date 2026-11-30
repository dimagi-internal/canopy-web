"""`access.writable_ids` answers what `access.can_write` answers, row by row.

The feed reads "may you act in it" once per page (`session_row.mark_writable`)
instead of a role read per row, so it is a second way to reach the same facts.
This holds it to the first, over every leg `role_for` has: the creator, a
participant row of each role, an agent's admins (owner, workspace owner, explicit
grant), the owner of the box a session was discovered on (by runner and by host),
a contact's conversation, a sensitive session with and without the person in it,
deleted words, and a reader with no way in at all.
"""
from __future__ import annotations

import itertools

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.canopy_sessions import access
from apps.canopy_sessions.models import RunnerBinding, Session, SessionParticipant
from apps.contacts.models import Contact
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership as M

pytestmark = pytest.mark.django_db

SENSITIVE = {"runner_requirements": ["sensitive_data"]}


def _user(name):
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw")


def test_the_bulk_read_matches_can_write_for_every_leg():
    jj, owner, granted, colleague, viewer = (_user(n) for n in ("jj", "owner", "granted", "colleague", "viewer"))
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    ws = Workspace.objects.create(slug="gs", display_name="GS", created_by=owner, parent=root)
    M.objects.create(user=owner, workspace=root, role=M.OWNER)
    for u in (jj, granted, colleague, viewer):
        M.objects.create(user=u, workspace=ws, role=M.EDITOR)
    agent = Agent.objects.create(slug="gshubdesk", name="G", workspace=ws, owner=colleague)
    AgentAdmin.objects.create(agent=agent, user=granted)
    box = Runner.objects.create(name="cloud-ec2-live", kind=Runner.CLOUD, host="cloud-1", owner=jj,
                                workspace=root, status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    # The box a session that fell off its report is found by, through its host.
    Runner.objects.create(name="old", kind=Runner.EMDASH, host="jj-mac", owner=jj, workspace=root)
    contact = Contact.objects.create(workspace=ws, email="worker@else.org")

    def session(*, by=None, origin=Session.ORIGIN_RUNNER, on=box, host=None, **kw):
        s = Session.objects.create(workspace=ws, agent=kw.pop("agent", agent), created_by=by,
                                   origin=origin, title="t", **kw)
        RunnerBinding.objects.create(session=s, runner=on, host=host or (on.host if on else ""),
                                     session_key=str(s.pk), live_seen_at=timezone.now())
        return s

    sessions = [
        session(),                                             # discovered on jj's box, colleague's agent
        session(on=None, host="jj-mac"),                       # fallen off its box, found by host
        session(by=colleague, origin=Session.ORIGIN_WEB),      # a chat a colleague started, on jj's box
        session(by=jj, origin=Session.ORIGIN_WEB),             # one jj started
        session(contact=contact, origin=Session.ORIGIN_WEB),   # a contact's conversation
        session(metadata=SENSITIVE),                           # sensitive, nobody in it
        session(metadata=SENSITIVE),                           # sensitive, jj in it as a viewer
        session(by=colleague, origin=Session.ORIGIN_WEB),      # colleague's, jj made an editor
        session(by=colleague, origin=Session.ORIGIN_WEB),      # colleague's, jj made a viewer
        session(content_deleted_at=timezone.now()),            # words deleted
        session(agent=None, on=None, host="", origin=Session.ORIGIN_WEB, by=None),  # nobody's web chat
    ]
    SessionParticipant.objects.create(session=sessions[6], user=jj, role=SessionParticipant.VIEWER)
    SessionParticipant.objects.create(session=sessions[7], user=jj, role=SessionParticipant.EDITOR)
    SessionParticipant.objects.create(session=sessions[8], user=jj, role=SessionParticipant.VIEWER)
    rows = list(Session.objects.filter(pk__in=[s.pk for s in sessions])
                .select_related("agent", "runner_binding__runner"))

    for user, s in itertools.product((jj, owner, granted, colleague, viewer), rows):
        assert (s.pk in access.writable_ids(user, rows)) == access.can_write(user, s), (user.username, sessions.index(s))
    # The cases that motivated it, spelled out.
    mine = access.writable_ids(jj, rows)
    assert sessions[0].pk in mine and sessions[1].pk in mine and sessions[3].pk in mine
    assert sessions[2].pk not in mine and sessions[4].pk not in mine
