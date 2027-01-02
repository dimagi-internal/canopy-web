"""A turn dispatched for one person (`turn_asker.READS_FOR`) that is cut off, moved or repeated: the turn that goes on
with it reads, mails and holds exactly what the first one did."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.agent_tasks import services as agent_tasks
from apps.agent_tasks.models import AgentTask
from apps.agents.credentials import delegations
from apps.canopy_sessions import (
    access,
    carry_on,
    child_failed,
    child_signals,
    handoff,
    lineage_api,
    ownership,
    person_wrote,
    placement,
    pr_watches,
)
from apps.canopy_sessions.models import HandoffArchive, RunnerBinding, Session, SessionHandoff, SessionParticipant
from apps.harness import initiator as who
from apps.connections.models import Connection
from apps.connections.services import started_by_owner
from apps.harness import agent_state, repeat, services, turn_agent_tokens, turn_asker
from apps.harness.models import Runner, RunnerLeave, Turn
from apps.slack import services as slack
from apps.tokens.models import PersonalToken
from tests.fixtures.brain_world import set_running

from .test_weekly_pass_one_grantor import _get, _person_turn, _reads, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db


@pytest.fixture
def x(w, settings):  # noqa: F811
    settings.CHAT_STUB_EXECUTOR = False
    w["box"].capabilities = {"sessions": True, "claude_code": True}
    w["box"].save()
    w["b2"] = Runner.objects.create(
        name="cloud-2", kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"], host="cloud-2", status=Runner.ONLINE,
        capabilities={"sessions": True, "claude_code": True}, last_heartbeat_at=timezone.now())
    w["channel"] = Session.objects.create(workspace=w["ws"], created_by=w["bo"], title="channel")
    SessionParticipant.objects.create(session=w["channel"], user=w["login"], role=SessionParticipant.VIEWER)
    w["other_work"] = Session.objects.create(workspace=w["ws"], origin=Session.ORIGIN_RUNNER, agent=w["trellis"])
    # The run's own session, and the run, made as the sweep makes it.
    w["s"] = Session.objects.create(workspace=w["ws"], origin=Session.ORIGIN_RUNNER, agent=w["trellis"])
    RunnerBinding.objects.create(session=w["s"], runner=w["box"], session_key="k", thread_key=str(w["s"].pk))
    w["run"], _ = _person_turn(w)
    Turn.objects.filter(pk=w["run"].pk).update(canopy_session=w["s"], session_key="k")
    w["run"].refresh_from_db()
    return w


def _login_of(x, turn):
    """The agent's login as a request inside `turn` carries it."""
    turn_agent_tokens.issue(turn, x["box"])
    login = type(x["login"]).objects.get(pk=x["login"].pk)
    row = PersonalToken.objects.filter(user=login).order_by("-pk").first()
    turn_asker.remember(login, {"type": "pat", "id": row.pk})
    return login


def _holds(x, turn) -> dict:
    """What `turn` can do while it runs, asked with the login the server gives it."""
    turn = set_running(turn, x)
    login = _login_of(x, turn)
    bearer = turn_agent_tokens.issue(turn, x["box"])["token"]
    stand = turn_asker.standing(login)
    return {
        "reads_for": turn_asker.reads_for_of(turn),
        "stands": stand and (stand.unattended, stand.reads_for),
        "roster": sorted(access.review_grantors(login).values_list("user__email", flat=True)),
        "reads": [n for n in ("lilis", "bos", "channel", "other_work") if _reads(bearer, x[n])],
        "may_mail": turn_asker.scoped_recipient(login),
        "github": delegations.github_refusal(turn),
        "agents_notes": agent_state.may_read(login, x["trellis"]),
    }


def _first(x) -> dict:
    held = _holds(x, x["run"])
    assert (held["reads"], held["may_mail"], held["reads_for"]) == (["lilis"], x["lili"].email, x["lili"].pk)
    return held


def _cut(x):
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.FAILED, finished_at=timezone.now())
    x["run"].refresh_from_db()
    return x["run"]


def _move(x, *, cut=None, via="cap_pause", by=None):
    by = by or x["owner"]
    placement.transfer_session(
        session=Session.objects.get(pk=x["s"].pk), placement=str(x["b2"].pk), brief="go on", user=by,
        cut_off=cut is not None, cut_off_turn=cut,
        initiator=who.for_user(by, via=via, assurance="" if cut else "session"))
    return SessionHandoff.objects.get(session=x["s"])


def _moved(h):
    h.refresh_from_db()
    return h.turn or handoff.settle(h).turn


def test_carried_on_where_it_is(x):
    first = _first(x)
    again = carry_on.after_cut_off(x["s"], _cut(x), ref={})
    assert again.pk != x["run"].pk and _holds(x, again) == first
    Turn.objects.filter(pk=again.pk).update(status=Turn.FAILED)
    assert _holds(x, carry_on.after_cut_off(x["s"], again, ref={})) == first


def test_not_moved_after_all(x):
    first = _first(x)
    assert _holds(x, carry_on.where_it_is(x["s"], source="cloud-1", turn=_cut(x), question=None, key="1")) == first


@pytest.mark.parametrize("via", ["cap_pause", "transfer"])
def test_carried_on_on_another_machine(x, via):
    first = _first(x)
    turn = _moved(_move(x, cut=_cut(x), via=via))
    assert turn.origin_ref[services.CONTINUES] == str(x["run"].pk) and _holds(x, turn) == first


def _reaches_nobody(x, turn):
    held = _holds(x, turn)
    assert (held["roster"], held["reads"], held["may_mail"], held["agents_notes"]) == ([], [], "", False)
    assert held["github"] == delegations.github_refusal(x["run"])


def test_moved_and_told_to_report_only(x):
    """The report runs for whoever's machine it left, whom canopy has not verified: it gets less, never more."""
    h = _move(x, cut=_cut(x))
    assert h.turn_id is None and person_wrote.stop_carry_on(x["s"]) == 1
    _reaches_nobody(x, _moved(h))


def test_moved_while_idle(x):
    first = _first(x)
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    turn = _moved(_move(x, via="transfer"))
    assert _holds(x, turn) == first
    # The person who moved it runs the agent, and still lends the turn nothing of theirs.
    assert turn.initiator_user == x["owner"] and turn_asker.accountable_person(turn) is None
    assert turn_asker.asked_by(_login_of(x, turn)) is None


def test_moving_it_gives_nobody_that_persons_sessions(x):
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    _reaches_nobody(x, _moved(_move(x, via="transfer", by=x["bo"])))


def test_a_late_restore(x):
    first = _first(x)
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    h = _move(x, via="transfer")
    moved = _moved(h)
    Turn.objects.filter(pk=moved.pk).update(status=Turn.DONE, finished_at=timezone.now())
    h.refresh_from_db()
    SessionHandoff.objects.filter(pk=h.pk).update(capture_status=SessionHandoff.CAPTURED)
    HandoffArchive.objects.create(handoff=h)
    h.refresh_from_db()
    asked = who.for_user(x["owner"], via="transfer", assurance=who.SESSION)
    assert _holds(x, handoff.restore_late(h, user=x["owner"], initiator=asked)) == first


def test_late_clones_from_a_leaving_machine(x, monkeypatch):
    first = _first(x)
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    h = _move(x, via="transfer")
    Turn.objects.filter(pk=_moved(h).pk).update(status=Turn.DONE, finished_at=timezone.now())
    SessionHandoff.objects.filter(pk=h.pk).update(close_status=SessionHandoff.KEPT,
                                                  restore_status=SessionHandoff.MISMATCH)
    RunnerLeave.objects.create(runner=x["box"], started_by=x["owner"])
    monkeypatch.setattr(handoff, "clones_on_their_way", lambda h: True)
    assert handoff.fetch_late_clones() == 1
    assert _holds(x, Turn.objects.filter(chat_session=x["s"]).order_by("-created_at").first()) == first


def test_moved_off_a_dead_machine_from_slack(x):
    first = _first(x)
    Turn.objects.filter(pk=x["run"].pk).update(agent=None, chat_session=x["s"], origin=Turn.ORIGIN_SLACK)
    Runner.objects.filter(pk=x["box"].pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=2))
    _closed, [again] = slack._requeue_stranded(x["s"], x["owner"], "slack:T1")
    Runner.objects.filter(pk=x["box"].pk).update(last_heartbeat_at=timezone.now())
    held = _holds(x, again)
    assert again.pk != x["run"].pk and held["reads_for"] == first["reads_for"] and held["github"] == first["github"]
    # The repeat is for somebody canopy has not verified here, so it reads and mails nobody.
    _reaches_nobody(x, again)


def test_an_agent_tasks_follow_up(x):
    first = _first(x)
    task = AgentTask.objects.create(agent=x["trellis"], name="t", created_by=x["login"], instructions="go",
                                    turn=x["run"], deadline_at=timezone.now() + dt.timedelta(hours=1))
    agent_tasks._nudge(task, _cut(x))
    task.refresh_from_db()
    assert task.turn_id != x["run"].pk and _holds(x, task.turn) == first


def test_repeated_for_whoever_asked_for_the_repeat(x):
    first = _first(x)
    asker, held = repeat.again(_cut(x), as_=who.for_user(x["owner"], via="slack:T1", assurance=who.SESSION))
    turn, _ = services.enqueue_turn(agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex,
                                    prompt="again", initiator=asker, origin_ref=held)
    assert _holds(x, turn) == first


def test_queued_again_it_is_the_same_turn(x):
    first = _first(x)
    Runner.objects.filter(pk=x["box"].pk).update(paused=True)
    assert services.requeue_capped(x["run"], attempt="a")
    assert _holds(x, x["run"]) == first


def test_it_may_set_no_wake_up(x):
    """Neither may the turn that goes on with it, whoever that one runs for."""
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    for turn in (x["run"], _moved(_move(x, via="transfer"))):
        login = _login_of(x, set_running(turn, x))
        with pytest.raises(pr_watches.WatchRefused):
            pr_watches.wait_for_a_time(login, getattr(login, turn_asker.CREDENTIAL_ATTR), minutes=10)
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)


@pytest.mark.parametrize("stamp", [None, {}, "x", {"user_id": "7"}, {"user_id": True}])
def test_a_limit_that_cannot_be_read_goes_on_as_nobodys(x, stamp):
    cut = _cut(x)
    Turn.objects.filter(pk=cut.pk).update(origin_ref={**cut.origin_ref, turn_asker.READS_FOR: stamp})
    cut.refresh_from_db()
    _reaches_nobody(x, carry_on.after_cut_off(x["s"], cut, ref={}))


def test_a_callers_copy_neither_sets_nor_changes_it(x):
    cut, bos = _cut(x), {turn_asker.READS_FOR: {"user_id": x["bo"].pk}}
    assert turn_asker.reads_for_of(carry_on.after_cut_off(x["s"], cut, ref=bos)) == x["lili"].pk
    Turn.objects.filter(pk=cut.pk).update(origin_ref={})
    cut.refresh_from_db()
    plain = carry_on.where_it_is(x["s"], source="b", turn=cut, question=None, key="2")
    assert turn_asker.reads_for_of(plain) is None and turn_asker.UNATTENDED_DISPATCH not in plain.origin_ref


def test_two_limits_that_differ_leave_nobody(x):
    one, other = ({turn_asker.READS_FOR: {"user_id": x["lili"].pk}}, x["bo"].pk)
    assert turn_asker.carried_scope(one, other)[turn_asker.READS_FOR] == {"user_id": turn_asker.NOBODY}


def test_a_caller_token_on_it_reads_its_own_conversation(x):
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    turn = _moved(_move(x, via="transfer"))
    within = set(Session.objects.filter(access.turn_reach(turn).q).values_list("pk", flat=True))
    assert within == {x["s"].pk}


def _idle_moved_by(x, by):
    Turn.objects.filter(pk=x["run"].pk).update(status=Turn.DONE, finished_at=timezone.now())
    return _moved(_move(x, via="transfer", by=by))


def test_moved_by_that_person_it_reads_theirs_and_not_the_agents_notes(x):
    held = _holds(x, _idle_moved_by(x, x["lili"]))
    assert (held["reads"], held["may_mail"], held["agents_notes"]) == (["lilis"], x["lili"].email, False)


def test_moved_by_an_admin_in_a_lower_role_it_reaches_nobody(x):
    turn = _idle_moved_by(x, x["owner"])
    Turn.objects.filter(pk=turn.pk).update(origin_ref={**turn.origin_ref, "acts_as": "editor"})
    _reaches_nobody(x, turn)


def test_its_childrens_news_lends_it_nothing(x):
    """A child's report or notice would start a turn for whoever moved it."""
    turn = _idle_moved_by(x, x["owner"])
    child = Session.objects.create(workspace=x["ws"], agent=x["trellis"], origin=Session.ORIGIN_RUNNER,
                                   ownership=ownership.MANAGED, parent_session=x["s"], parent_turn=turn)
    assert lineage_api.report_person(child) is None and child_signals._target(child) is None
    failed = Turn.objects.create(agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key="c", status=Turn.FAILED,
                                 canopy_session=child)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    told = child_failed._tell_parent(failed.pk)
    held = _holds(x, told)
    assert (held["reads_for"], held["reads"], held["may_mail"]) == (x["lili"].pk, ["lilis"], x["lili"].email)


def test_moved_again_before_the_first_move_started(x):
    """The run is tied to its session by the key alone, which the first move took off the binding."""
    Turn.objects.filter(pk=x["run"].pk).update(canopy_session=None)
    first = _idle_moved_by(x, x["owner"])
    Turn.objects.filter(pk=first.pk).update(status=Turn.CANCELLED, finished_at=timezone.now())
    placement.transfer_session(
        session=Session.objects.get(pk=x["s"].pk), placement=str(x["box"].pk), brief="go on", user=x["owner"],
        initiator=who.for_user(x["owner"], via="transfer", assurance="session"))
    again = _moved(SessionHandoff.objects.filter(session=x["s"]).order_by("-created_at").first())
    assert again.pk != first.pk and turn_asker.reads_for_of(again) == x["lili"].pk


def test_a_run_of_another_session_under_the_same_key_is_not_its(x):
    other = Turn.objects.create(
        agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key="o", status=Turn.DONE, session_key="k",
        claimed_by=x["box"], canopy_session=x["other_work"], origin_ref={turn_asker.READS_FOR: {"user_id": x["bo"].pk}})
    assert turn_asker.reads_for_of(_idle_moved_by(x, x["owner"])) == x["lili"].pk
    SessionHandoff.objects.all().delete()
    Turn.objects.exclude(pk=other.pk).delete()
    RunnerBinding.objects.filter(session=x["s"]).update(runner=x["box"], session_key="k")
    placement.transfer_session(
        session=Session.objects.get(pk=x["s"].pk), placement=str(x["b2"].pk), brief="go on", user=x["owner"],
        initiator=who.for_user(x["owner"], via="transfer", assurance="session"))
    plain = _moved(SessionHandoff.objects.get(session=x["s"]))
    assert turn_asker.reads_for_of(plain) is None


def test_that_person_in_a_lower_role_reads_no_notes_of_the_agents(x):
    turn = _idle_moved_by(x, x["owner"])
    Turn.objects.filter(pk=turn.pk).update(origin_ref={
        **turn.origin_ref, turn_asker.READS_FOR: {"user_id": x["owner"].pk}, "acts_as": "editor"})
    assert _holds(x, turn)["agents_notes"] is False


def test_its_own_report_to_the_conversation_it_came_from(x):
    parent = Session.objects.create(workspace=x["ws"], agent=x["trellis"], created_by=x["owner"])
    SessionParticipant.objects.create(session=parent, user=x["owner"], role=SessionParticipant.OWNER)
    turn = _idle_moved_by(x, x["owner"])
    Session.objects.filter(pk=x["s"].pk).update(parent_session=parent)
    turn = set_running(turn, x)
    bearer = turn_agent_tokens.issue(turn, x["box"])["token"]
    r = Client().post("/api/canopy-sessions/lineage/report-back", {"turn_id": str(turn.pk), "summary": "done"},
                      content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {bearer}")
    assert r.status_code in (200, 201), r.content
    assert turn_asker.reads_for_of(Turn.objects.get(chat_session=parent)) == x["lili"].pk


def test_it_uses_no_connection_of_whoever_moved_it(x):
    conn, turn = Connection(user=x["owner"]), _idle_moved_by(x, x["owner"])
    assert not started_by_owner(conn, turn)
    Turn.objects.filter(pk=turn.pk).update(origin_ref={})
    turn.refresh_from_db()
    assert started_by_owner(conn, turn)
