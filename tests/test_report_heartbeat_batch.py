"""The ~10s session report writes the bindings it only re-observed in ONE statement.

Prod's slow-request log named it: `39xUPDATE canopy_sessions_runnerbinding` per
report, one per open session, every ten seconds from every box. A binding whose
identity (whose box, which session and task) did not change is a heartbeat; its
liveness, status and screen still land, just together."""
import datetime as dt
import re

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding
from apps.harness import session_sync
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


class _Reported:
    def __init__(self, task, status="", question=None, last=None):
        self.emdash_task = task
        self.project = "canopy-web"
        self.status = status
        self.last_interacted_at = last
        self.recent_messages = []
        self.question = question


def _ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    runner = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, host="jj-mbp", owner=user, workspace=ws)
    return ws, runner


_ONE_ROW = re.compile(r'WHERE "canopy_sessions_runnerbinding"\."id" = \d+$')


def _binding_updates(ctx) -> int:
    return sum(1 for q in ctx.captured_queries
               if q["sql"].startswith('UPDATE "canopy_sessions_runnerbinding"'))


def _row_saves(ctx) -> int:
    """UPDATEs of one binding by its key: a `save()`, as opposed to the batch."""
    return sum(1 for q in ctx.captured_queries
               if q["sql"].startswith('UPDATE "canopy_sessions_runnerbinding"') and _ONE_ROW.search(q["sql"]))


def _report_twice(runner, ws, tasks):
    session_sync.replace_reported_sessions(runner, ws, [_Reported(t) for t in tasks])
    with CaptureQueriesContext(connection) as ctx:
        session_sync.replace_reported_sessions(runner, ws, [_Reported(t, status="working") for t in tasks])
    return ctx


def test_a_repeat_report_costs_the_same_for_two_sessions_or_eight():
    ws, runner = _ctx()
    few = _report_twice(runner, ws, ["a", "b"])
    many = _report_twice(runner, ws, [f"t{i}" for i in range(8)])
    assert _row_saves(few) == _row_saves(many) == 0
    assert _binding_updates(few) == _binding_updates(many)


def test_a_repeat_report_still_writes_each_binding():
    ws, runner = _ctx()
    tasks = [f"task-{i}" for i in range(6)]
    session_sync.replace_reported_sessions(runner, ws, [_Reported(t) for t in tasks])
    before = {b.session_key: b.live_seen_at for b in RunnerBinding.objects.all()}

    session_sync.replace_reported_sessions(runner, ws, [_Reported(t, status="working") for t in tasks])

    for b in RunnerBinding.objects.all():
        assert b.status == "working"
        assert b.live_seen_at > before[b.session_key]
        assert b.reported_at == b.live_seen_at


def test_what_the_heartbeat_observes_still_lands():
    """The fields a report writes through on every pass, including the ones that
    CLEAR (a dialog answered at the laptop, an engine gone quiet)."""
    ws, runner = _ctx()
    menu = {"question": "Proceed?", "options": ["Yes", "No"]}
    seen = timezone.now() - dt.timedelta(seconds=5)
    session_sync.replace_reported_sessions(runner, ws, [_Reported("a", question=menu, last=seen)])
    b = RunnerBinding.objects.get(session_key="a")
    assert b.pending_question
    updated = b.updated_at

    session_sync.replace_reported_sessions(runner, ws, [_Reported("a", question=None, last=seen)])

    b.refresh_from_db()
    assert b.pending_question is None
    assert b.last_interacted_at == seen
    assert b.updated_at > updated


def test_a_binding_whose_identity_changes_is_saved_on_its_own():
    """A filled-in blank (here the legacy empty host) is identity, which later
    lookups in the same report read from the row, so it is not deferred."""
    ws, runner = _ctx()
    session_sync.replace_reported_sessions(runner, ws, [_Reported("a"), _Reported("b")])
    RunnerBinding.objects.filter(session_key="a").update(host="")

    with CaptureQueriesContext(connection) as ctx:
        session_sync.replace_reported_sessions(runner, ws, [_Reported("a"), _Reported("b")])

    assert _row_saves(ctx) == 1  # "a" saved alone, "b" in the batch
    assert RunnerBinding.objects.get(session_key="a").host == runner.host
