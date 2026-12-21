"""The report path upserts a durable Session(origin=runner) + RunnerBinding
per reported emdash session, keyed by (runner, session_key) — plus (host,
session_key) recovery for a binding this runner previously released — replacing
the deleted EmdashSession model."""
from __future__ import annotations

import pytest
from types import SimpleNamespace

from django.contrib.auth import get_user_model

from apps.harness.session_sync import replace_reported_sessions
from apps.harness.models import Runner
from apps.canopy_sessions.models import Session, RunnerBinding
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def _reported(task, msgs, project="canopy-web"):
    return SimpleNamespace(
        emdash_task=task, project=project, status="running",
        last_interacted_at=None, recent_messages=msgs,
    )


def _user():
    return get_user_model().objects.create(username="jj", email="jj@dimagi.com")


def test_report_creates_session_and_binding():
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL, owner=jj)
    n = replace_reported_sessions(runner, ws, [_reported("feat-x", [{"role": "assistant", "text": "hi"}])])
    assert n == 1
    b = RunnerBinding.objects.get(runner=runner, session_key="feat-x")
    assert b.session.origin == Session.ORIGIN_RUNNER
    assert b.tail == [{"role": "assistant", "text": "hi"}]


def test_report_is_idempotent_and_updates_tail():
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL, owner=jj)
    replace_reported_sessions(runner, ws, [_reported("feat-x", [{"role": "user", "text": "a"}])])
    replace_reported_sessions(runner, ws, [_reported("feat-x", [{"role": "assistant", "text": "b"}])])
    assert Session.objects.filter(runner_binding__session_key="feat-x").count() == 1
    b = RunnerBinding.objects.get(runner=runner, session_key="feat-x")
    assert b.tail == [{"role": "assistant", "text": "b"}]


def test_dropped_session_keeps_both_its_session_and_its_runner():
    """Falling off a report is the NORMAL end of life (emdash deletes a closed task),
    not a reason to forget which box the session lived on. Liveness is live_seen_at
    going stale, not the FK going null."""
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL, owner=jj)
    replace_reported_sessions(runner, ws, [_reported("feat-x", [])])
    seen_when_live = RunnerBinding.objects.get(session_key="feat-x").live_seen_at

    replace_reported_sessions(runner, ws, [])  # feat-x no longer open

    b = RunnerBinding.objects.get(session_key="feat-x")
    assert b.runner_id == runner.id  # identity survives
    assert b.live_seen_at == seen_when_live, "liveness clock stops; it is not bumped"
    assert Session.objects.filter(runner_binding=b).exists()  # session kept


def test_a_dropped_session_reappearing_revives_the_same_row():
    """The clear nulls the live FK, so the upsert lookup must not key on it: a task
    that drops off a report and comes back is the SAME session, not a fork. Recovery
    is scoped by host — emdash task names collide across machines."""
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(
        name="laptop", workspace=ws, location=Runner.LOCAL, host="jj@air", owner=jj
    )
    replace_reported_sessions(runner, ws, [_reported("feat-x", [])])
    original = RunnerBinding.objects.get(session_key="feat-x")

    replace_reported_sessions(runner, ws, [])          # dropped: live pointer cleared
    replace_reported_sessions(runner, ws, [_reported("feat-x", [])])  # and back

    assert Session.objects.count() == 1                # no fork
    revived = RunnerBinding.objects.get(session_key="feat-x")
    assert revived.pk == original.pk
    assert revived.session_id == original.session_id
    assert revived.runner_id == runner.id


def test_recovery_of_a_released_binding_is_host_scoped():
    """A DIFFERENT machine reporting the same task name must not claim the released
    row — it gets its own session."""
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    air = Runner.objects.create(name="air", workspace=ws, location=Runner.LOCAL, owner=jj, host="jj@air")
    mini = Runner.objects.create(name="mini", workspace=ws, location=Runner.LOCAL, owner=jj, host="jj@mini")

    replace_reported_sessions(air, ws, [_reported("feat-x", [])])
    replace_reported_sessions(air, ws, [])  # air releases it
    replace_reported_sessions(mini, ws, [_reported("feat-x", [])])

    assert Session.objects.count() == 2
    assert RunnerBinding.objects.get(runner=mini, session_key="feat-x").host == "jj@mini"
    # air's row keeps ITS identity — the point is that mini did not take it over.
    assert RunnerBinding.objects.get(host="jj@air", session_key="feat-x").runner_id == air.id


def test_recovery_does_not_fuse_two_runners_with_blank_host():
    """Two distinct runners that both have host="" (legacy/unheartbeated) each
    report the same task name and then release it. Runner B's fresh report must
    NOT recover runner A's released binding — the null-recovery branch requires a
    non-blank host, so a blank host never matches. Runner B gets its OWN session."""
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    a = Runner.objects.create(name="a", workspace=ws, location=Runner.LOCAL, owner=jj, host="")
    b = Runner.objects.create(name="b", workspace=ws, location=Runner.LOCAL, owner=jj, host="")

    replace_reported_sessions(a, ws, [_reported("feat-x", [])])
    binding_a = RunnerBinding.objects.get(runner=a, session_key="feat-x")
    session_a = binding_a.session_id

    replace_reported_sessions(a, ws, [])  # a stops reporting it

    replace_reported_sessions(b, ws, [_reported("feat-x", [])])

    assert Session.objects.count() == 2  # no fusion: b got its own session

    binding_a.refresh_from_db()
    assert binding_a.runner_id == a.id
    assert binding_a.session_id == session_a  # a's binding/session untouched

    binding_b = RunnerBinding.objects.get(runner=b, session_key="feat-x")
    assert binding_b.pk != binding_a.pk
    assert binding_b.session_id != session_a


def test_list_visible_sessions_maps_to_wire_shape():
    from django.utils import timezone

    from apps.harness.session_sync import list_visible_sessions
    from apps.workspaces.services import ensure_member
    from apps.workspaces.models import WorkspaceMembership

    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    ensure_member(ws, jj, WorkspaceMembership.OWNER)
    runner = Runner.objects.create(
        name="laptop", workspace=ws, location=Runner.LOCAL,
        status=Runner.ONLINE, owner=jj, last_heartbeat_at=timezone.now(),
    )
    replace_reported_sessions(runner, ws, [_reported("feat-x", [{"role": "assistant", "text": "hi"}])])
    rows = list_visible_sessions(jj)
    assert len(rows) == 1
    r = rows[0]
    assert r.emdash_task == "feat-x"
    assert r.recent_messages == [{"role": "assistant", "text": "hi"}]
    assert r.runner_name == "laptop"


# --- the project is half the key -------------------------------------------
#
# An emdash task name is scoped to a project, so `issues` under `ace` and `issues`
# under `connect-labs` are two conversations. Keying the binding on the bare name
# fused them; see RunnerBinding.emdash_project.


def _ws_runner():
    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(
        name="laptop", workspace=ws, location=Runner.LOCAL, host="jj@air", owner=jj
    )
    return ws, runner


def test_same_name_in_two_projects_is_two_sessions():
    """The expensive half: the report DEDUPLICATES before it upserts, so a
    concurrently-open namesake in another repo was not merely mislabelled — it was
    dropped from the report entirely, with no row and no error."""
    ws, runner = _ws_runner()

    replace_reported_sessions(runner, ws, [
        _reported("issues", [{"role": "user", "text": "ace"}], project="ace"),
        _reported("issues", [{"role": "user", "text": "labs"}], project="connect-labs"),
    ])

    bindings = {b.emdash_project: b for b in RunnerBinding.objects.all()}
    assert set(bindings) == {"ace", "connect-labs"}
    assert bindings["ace"].session_id != bindings["connect-labs"].session_id
    assert bindings["ace"].session.project == "ace"
    assert bindings["connect-labs"].session.project == "connect-labs"
    assert bindings["connect-labs"].tail == [{"role": "user", "text": "labs"}]


def test_a_name_reused_in_another_project_does_not_inherit_the_first_session():
    """An `ace` task called `issues` claims the name; a
    connect-labs task of the same name weeks later must not be served under it, or the
    session reported `project: "ace"` while running `gh ... -R .../connect-labs`."""
    ws, runner = _ws_runner()

    replace_reported_sessions(runner, ws, [_reported("issues", [], project="ace")])
    ace_session = RunnerBinding.objects.get(emdash_project="ace").session_id

    replace_reported_sessions(runner, ws, [])  # the ace task is closed and deleted
    replace_reported_sessions(runner, ws, [_reported("issues", [], project="connect-labs")])

    labs = RunnerBinding.objects.get(emdash_project="connect-labs")
    assert labs.session_id != ace_session
    assert labs.session.project == "connect-labs"
    assert Session.objects.get(pk=ace_session).project == "ace", "the old row is not relabelled"


def test_a_legacy_binding_with_no_project_is_adopted_and_filled():
    """Rows written before the column existed carry a blank. They must still be
    recognised on the first report after deploy — a miss would fork a duplicate
    session for every live conversation at once — and then filled, so the hole
    closes behind them."""
    ws, runner = _ws_runner()
    replace_reported_sessions(runner, ws, [_reported("feat-x", [], project="canopy-web")])
    RunnerBinding.objects.update(emdash_project="")
    Session.objects.update(project="")
    before = RunnerBinding.objects.get().pk

    replace_reported_sessions(runner, ws, [_reported("feat-x", [], project="canopy-web")])

    binding = RunnerBinding.objects.get()
    assert binding.pk == before, "adopted, not forked"
    assert binding.emdash_project == "canopy-web"
    assert binding.session.project == "canopy-web", "and the stale label is repaired"


def test_an_agent_chat_keeps_its_blank_project():
    """`Session.project` is blank for an agent chat by constraint (you chat WITH an
    agent or IN a project, never both). The label repair must not violate that even
    though emdash runs the task under the agent's own repo."""
    from apps.agents.models import Agent

    ws, runner = _ws_runner()
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    session = Session.objects.create(
        workspace=ws, agent=agent, origin=Session.ORIGIN_RUNNER, title="chat"
    )
    RunnerBinding.objects.create(
        session=session, runner=runner, host=runner.host,
        session_key="chat", emdash_project="hal",
    )

    replace_reported_sessions(runner, ws, [_reported("chat", [], project="hal")])

    session.refresh_from_db()
    assert session.project == ""
    assert session.agent_id == agent.id
    assert RunnerBinding.objects.count() == 1


def test_reporting_one_project_does_not_revive_anothers_archived_namesake():
    """The un-archive step keyed on `session_key__in=now_keys`, which a namesake in
    a different project satisfies."""
    ws, runner = _ws_runner()
    replace_reported_sessions(runner, ws, [_reported("issues", [], project="ace")])
    ace = RunnerBinding.objects.get(emdash_project="ace").session
    Session.objects.filter(pk=ace.pk).update(status=Session.ARCHIVED)

    replace_reported_sessions(runner, ws, [_reported("issues", [], project="connect-labs")])

    ace.refresh_from_db()
    assert ace.status == Session.ARCHIVED


# --- a chat's task whose record-session never landed ---------------------------

def _chat_with_turn(task="c-hello-3bda", claimed=True):
    """An agent chat whose turn's runner created `task` but never linked it (the
    record-session call failed), as Slack turn f7cb8694 did mid-deploy."""
    import uuid

    from apps.agents.models import Agent
    from apps.harness.models import Turn

    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL,
                                   host="jj@mbp", owner=jj)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws)
    chat = Session.objects.create(workspace=ws, agent=eva, created_by=jj, title="hello")
    Turn.objects.create(chat_session=chat, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hello",
                        idempotency_key=uuid.uuid4().hex, session_key=task,
                        claimed_by=runner if claimed else None)
    return runner, ws, chat


def test_an_unlinked_chat_task_is_bound_to_its_chat_not_filed_as_a_new_session():
    runner, ws, chat = _chat_with_turn()
    replace_reported_sessions(runner, ws, [_reported("c-hello-3bda", [], project="eva")])
    b = RunnerBinding.objects.get(session_key="c-hello-3bda")
    assert b.session_id == chat.pk, "one conversation, one row"
    assert b.thread_key == str(chat.pk), "the chat's next turn reuses this task"
    assert b.runner_id == runner.pk and b.emdash_project == "eva"
    assert Session.objects.count() == 1


def test_a_chat_already_on_a_task_is_never_moved_to_another():
    runner, ws, chat = _chat_with_turn()
    RunnerBinding.objects.create(session=chat, session_key="c-other-1111", emdash_project="eva",
                                 thread_key=str(chat.pk), runner=runner, host=runner.host)
    replace_reported_sessions(runner, ws, [_reported("c-hello-3bda", [], project="eva")])
    assert RunnerBinding.objects.get(session=chat).session_key == "c-other-1111"


def test_another_runners_turn_binds_nothing():
    runner, ws, chat = _chat_with_turn(claimed=False)
    replace_reported_sessions(runner, ws, [_reported("c-hello-3bda", [], project="eva")])
    assert not RunnerBinding.objects.filter(session=chat).exists()


def test_a_mail_turns_task_never_binds_its_threads_anchor():
    # Eva's "Ep 101" (15 Dec): the laptop saw the mail turn's task before it was
    # linked, bound it to the turn's chat_session — the thread's ANCHOR — and the
    # anchor showed the laptop as its runner from then on.
    import uuid

    from apps.agents.models import Agent
    from apps.harness import session_sync
    from apps.harness.models import Turn

    jj = _user()
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    runner = Runner.objects.create(name="laptop", workspace=ws, location=Runner.LOCAL,
                                   host="jj@mbp", owner=jj)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws)
    anchor = session_sync.email_thread_session(eva, "1a27ba993bc1e1e2", "Ep 101")
    Turn.objects.create(chat_session=anchor, origin=Turn.ORIGIN_EMAIL, idempotency_key=uuid.uuid4().hex,
                        session_key="c-ep-101-e1e2", claimed_by=runner,
                        origin_ref={"thread_id": "1a27ba993bc1e1e2"})
    replace_reported_sessions(runner, ws, [_reported("c-ep-101-e1e2", [], project="eva")])
    assert not RunnerBinding.objects.filter(session=anchor).exists()
    assert list(RunnerBinding.objects.filter(session_key="c-ep-101-e1e2")
                .values_list("session_id", flat=True)) != [anchor.pk]
