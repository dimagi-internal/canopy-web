"""A turn that goes on with one held to one person (`turn_asker.READS_FOR`): it may do what the same turn could do before
it was held to anything, AND what the first one may. Never more than either, on every route and for every reader."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.agent_tasks import services as agent_tasks
from apps.agent_tasks.models import AgentTask
from apps.agents.credentials import delegations
from apps.agents.models import AgentProject
from apps.approvals import asker as approvals
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions import (
    carry_on,
    child_failed,
    child_signals,
    handoff,
    ownership,
    person_wrote,
    placement,
    pr_watches,
)
from apps.canopy_sessions.models import HandoffArchive, RunnerBinding, Session, SessionHandoff, SessionParticipant
from apps.connections.models import Connection
from apps.connections.services import started_by_owner
from apps.harness import agent_state, caller_tokens, repeat, services, turn_agent_tokens, turn_asker
from apps.harness import initiator as who
from apps.harness.models import AgentSchedule, Runner, RunnerLeave, Turn
from apps.mail import api as mail_api
from apps.slack import services as slack
from apps.tokens.models import PersonalToken
from apps.workspaces import role_cap
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.brain_world import set_running

from .test_weekly_pass_one_grantor import _dispatch, _get, _person_turn, _reads, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db


@pytest.fixture
def x(w, settings):  # noqa: F811
    settings.CHAT_STUB_EXECUTOR = False
    w["box"].capabilities = {"sessions": True, "claude_code": True}
    w["box"].save()
    w["b2"] = Runner.objects.create(
        name="cloud-2", kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"], host="cloud-2", status=Runner.ONLINE,
        capabilities={"sessions": True, "claude_code": True}, last_heartbeat_at=timezone.now())
    w["channel"] = Session.objects.create(workspace=w["ws"], created_by=w["bo"], title="channel", agent=w["trellis"])
    SessionParticipant.objects.create(session=w["channel"], user=w["login"], role=SessionParticipant.VIEWER)
    # The run's own session, and the run, made as the sweep makes it.
    w["own"] = w["s"] = Session.objects.create(workspace=w["ws"], origin=Session.ORIGIN_RUNNER, agent=w["trellis"])
    RunnerBinding.objects.create(session=w["s"], runner=w["box"], session_key="k", thread_key=str(w["s"].pk))
    w["run"], _ = _person_turn(w)
    Turn.objects.filter(pk=w["run"].pk).update(canopy_session=w["s"], session_key="k", claimed_at=timezone.now())
    w["run"].refresh_from_db()
    w["others_child"] = Session.objects.create(
        workspace=w["ws"], origin=Session.ORIGIN_RUNNER, agent=w["trellis"], ownership=ownership.MANAGED,
        owner_agent=w["trellis"], parent_session=w["channel"])
    return w


SESSIONS = ("lilis", "bos", "channel", "others_child", "own")


def _login_of(x, turn):
    """The agent's login as a request inside `turn` carries it."""
    turn_agent_tokens.issue(turn, x["box"])
    login = type(x["login"]).objects.get(pk=x["login"].pk)
    turn_asker.remember(login, {"type": "pat", "id": PersonalToken.objects.filter(user=login).order_by("-pk").first().pk})
    return login


def _mails(login, x) -> set[str]:
    out = set()
    for name in ("lili", "bo"):
        try:
            mail_api._check_scoped_recipients(login, [x[name].email], [], [])
            out.add(name)
        except Exception as e:  # noqa: BLE001 — the refusal is the answer
            assert "only to them" in str(e)
    return out


def _may(x, turn, *, starts=True) -> set[str]:
    """All `turn` may do while it runs, each as one line."""
    turn = set_running(turn, x)
    bearer = turn_agent_tokens.issue(turn, x["box"])["token"]
    caller = caller_tokens.mint(turn, scoped=True)
    login = _login_of(x, turn)
    may = {f"read {n}" for n in SESSIONS if _reads(bearer, x[n])}
    may |= {f"caller token: read {n}" for n in SESSIONS if _reads(caller, x[n])}
    if (reader := caller_tokens.resolve(caller).user) is not None:
        may.add(f"caller token: read as {next(n for n in ('owner', 'lili', 'bo', 'login') if x[n] == reader)}")
    people = _get(bearer, "/api/people/session-reviewers/granted-to-me/").json()["people"]
    may |= {f"see that {p['email'].split('@')[0]} enrolled" for p in people}
    may |= {f"mail {n}" for n in _mails(login, x)}
    if agent_state.may_read(login, x["trellis"]):
        may.add("read the agent's notes")
    if "one person's sessions" not in delegations.github_refusal(turn):
        may.add("use GitHub")
    may |= {f"act for {n}" for n in ("owner", "lili", "bo")
            if x[n] in (turn_asker.lending_person(turn), getattr(turn_asker.asked_by(login), "user", None))}
    may |= {f"use a connection of {n}'s" for n in ("owner", "lili", "bo") if started_by_owner(Connection(user=x[n]), turn)}
    if not starts:
        return may
    if _schedules(x, bearer).status_code == 201:
        may.add("set up a schedule")
    try:
        pr_watches.wait_for_a_time(login, getattr(login, turn_asker.CREDENTIAL_ATTR), minutes=10)
        may.add("be woken later")
    except pr_watches.WatchRefused:
        pass
    r = _dispatch(bearer, parent={"turn": str(turn.pk)})
    assert r.status_code == 201, r.content
    child = _may(x, Turn.objects.get(pk=r.json()["id"]), starts=False)
    return may | {f"what it starts: {line}" for line in child}


def _schedules(x, bearer):
    return Client().post(f"/api/agents/{x['trellis'].slug}/schedules/", content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {bearer}",
                         data={"name": uuid.uuid4().hex, "cron": "0 9 * * *", "prompt": "go", "timezone": "UTC"})


# --- the routes ------------------------------------------------------------------------------

def _end(turn, status=Turn.DONE):
    Turn.objects.filter(pk=turn.pk).update(status=status, finished_at=timezone.now())
    turn.refresh_from_db()
    return turn


def _move(x, *, cut=None, via="transfer", by="owner", to="b2"):
    user = x[by] if by else None
    placement.transfer_session(
        session=Session.objects.get(pk=x["s"].pk), placement=str(x[to].pk), brief="go on", user=user,
        cut_off=cut is not None, cut_off_turn=cut,
        initiator=who.for_user(user, via=via, assurance="session") if user else who.system(via=via))
    return SessionHandoff.objects.filter(session=x["s"]).order_by("-created_at").first()


def _moved(h):
    h.refresh_from_db()
    return h.turn or handoff.settle(h).turn


def _idle(x, by="owner"):
    _end(x["run"])
    return _moved(_move(x, by=by))


def _unverified(x):
    _end(x["run"])
    placement.transfer_session(session=x["s"], placement=str(x["b2"].pk), brief="go on", user=x["owner"])
    return _moved(SessionHandoff.objects.get(session=x["s"]))


def _cut_twice(x):
    again = carry_on.after_cut_off(x["s"], _end(x["run"], Turn.FAILED), ref={})
    return carry_on.after_cut_off(x["s"], _end(again, Turn.FAILED), ref={})


def _report_only(x):
    h = _move(x, cut=_end(x["run"], Turn.FAILED), via="cap_pause")
    assert h.turn_id is None and person_wrote.stop_carry_on(x["s"]) == 1
    return _moved(h)


def _moved_twice(x):
    """The run is tied to its session by the key alone, which the first move took off the binding."""
    Turn.objects.filter(pk=x["run"].pk).update(canopy_session=None)
    _end(_idle(x), Turn.CANCELLED)
    return _moved(_move(x, to="box"))


def _late_restore(x):
    _end(x["run"])
    h = _move(x)
    _end(_moved(h))
    SessionHandoff.objects.filter(pk=h.pk).update(capture_status=SessionHandoff.CAPTURED)
    HandoffArchive.objects.create(handoff=h)
    h.refresh_from_db()
    return handoff.restore_late(h, user=x["owner"], initiator=who.for_user(x["owner"], via="transfer",
                                                                          assurance=who.SESSION))


def _late_clones(x):
    _end(x["run"])
    h = _move(x)
    _end(_moved(h))
    SessionHandoff.objects.filter(pk=h.pk).update(close_status=SessionHandoff.KEPT,
                                                  restore_status=SessionHandoff.MISMATCH)
    RunnerLeave.objects.create(runner=x["box"], started_by=x["owner"])
    with pytest.MonkeyPatch.context() as m:
        m.setattr(handoff, "clones_on_their_way", lambda h: True)
        assert handoff.fetch_late_clones() == 1
    return Turn.objects.filter(chat_session=x["s"]).order_by("-created_at").first()


def _from_slack(x):
    Turn.objects.filter(pk=x["run"].pk).update(agent=None, chat_session=x["s"], origin=Turn.ORIGIN_SLACK)
    Runner.objects.filter(pk=x["box"].pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=2))
    _closed, [again] = slack._requeue_stranded(x["s"], x["owner"], "slack:T1")
    Runner.objects.filter(pk=x["box"].pk).update(last_heartbeat_at=timezone.now())
    return again


def _task_follow_up(x):
    task = AgentTask.objects.create(agent=x["trellis"], name="t", created_by=x["login"], instructions="go",
                                    turn=x["run"], deadline_at=timezone.now() + dt.timedelta(hours=1))
    agent_tasks._nudge(task, _end(x["run"], Turn.FAILED))
    task.refresh_from_db()
    return task.turn


def _repeated(x):
    asker, held = repeat.again(_end(x["run"]), as_=who.for_user(x["owner"], via="slack:T1", assurance=who.SESSION))
    return services.enqueue_turn(agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key="again", prompt="again",
                                 initiator=asker, origin_ref=held)[0]


def _with_child(x):
    turn = _end(_idle(x))
    child = Session.objects.create(workspace=x["ws"], agent=x["trellis"], origin=Session.ORIGIN_RUNNER,
                                   ownership=ownership.MANAGED, owner_agent=x["trellis"], parent_session=x["s"],
                                   parent_turn=turn)
    return child, Turn.objects.create(agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key="c",
                                      status=Turn.FAILED, canopy_session=child, claimed_by=x["box"],
                                      initiator_kind=who.USER, initiator_user=x["login"])


def _child_failed(x):
    return child_failed._tell_parent(_with_child(x)[1].pk)


def _child_asks(x):
    return child_signals._tell(_with_child(x)[0], via=child_signals.VIA_ASKED, key="1", text="a question")


def _child_reports(x):
    _child, works = _with_child(x)
    bearer = turn_agent_tokens.issue(set_running(works, x), x["box"])["token"]
    r = Client().post("/api/canopy-sessions/lineage/report-back", {"turn_id": str(works.pk), "summary": "done"},
                      content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {bearer}")
    assert r.status_code in (200, 201) and r.json()["status"] == "sent", r.content
    _end(works)
    return Turn.objects.get(pk=r.json()["turn_id"])


def _approval_news(x):
    _end(_idle(x))
    return approvals._say(ApprovalRequest(session=x["s"]), "a1", "stopped")


ROUTES = {
    "cut off, carried on where it is": lambda x: carry_on.after_cut_off(x["s"], _end(x["run"], Turn.FAILED), ref={}),
    "cut off twice": _cut_twice,
    "not moved after all": lambda x: carry_on.where_it_is(
        x["s"], source="cloud-1", turn=_end(x["run"], Turn.FAILED), question=None, key="1"),
    "cut off and moved": lambda x: _moved(_move(x, cut=_end(x["run"], Turn.FAILED))),
    "cut off and moved after a usage limit": lambda x: _moved(
        _move(x, cut=_end(x["run"], Turn.FAILED), via="cap_pause")),
    "told to report only": _report_only,
    "moved idle by an admin": _idle,
    "moved idle by someone else": lambda x: _idle(x, by="bo"),
    "moved idle by that person": lambda x: _idle(x, by="lili"),
    "moved idle by canopy": lambda x: _idle(x, by=None),
    "moved idle, nobody vouched for": _unverified,
    "moved twice": _moved_twice,
    "a late restore": _late_restore,
    "late clones": _late_clones,
    "sent again from Slack": _from_slack,
    "an agent task's follow-up": _task_follow_up,
    "asked again by an admin": _repeated,
    "told that a child failed": _child_failed,
    "told that a child asks": _child_asks,
    "told a child's report": _child_reports,
    "told of an approval": _approval_news,
}


# --- what each could do before, measured at d26174d91 with `_may`, where no limit went on ------

def _starts(*lines) -> set[str]:
    return {f"what it starts: {line}" for line in lines}


#: The first turn, dispatched for lili.
FIRST = {"mail lili", "read lilis", "see that lili enrolled", "read the agent's notes", "set up a schedule",
         "caller token: read as login", "caller token: read channel", "caller token: read others_child",
         "caller token: read own"}
FIRST |= _starts(*FIRST - {"set up a schedule"})
#: Any turn that goes on with it, whoever it answers to.
_ANY = {"mail lili", "mail bo", "read channel", "read others_child", "read own", "use GitHub"}
_THE_AGENTS = {f"caller token: read {n}" for n in ("channel", "others_child", "own")}
_ALL = _ANY | {"set up a schedule"} | _starts(*_ANY, *_THE_AGENTS, "caller token: read as login")
_EVERYONES = {"read the agent's notes", "see that lili enrolled", "see that bo enrolled"}
_ADMINS = _EVERYONES | {"read lilis", "read bos"}
NOBODYS = _ALL | _THE_AGENTS | {"caller token: read as login"}
UNVOUCHED = _ALL | _THE_AGENTS | {"caller token: read as owner"}
NEWS = UNVOUCHED | _ADMINS | {"act for owner", "be woken later"}
ADMINS = NEWS | {"use a connection of owner's"} | _starts(*_ADMINS, "act for owner")
CANOPYS = _ALL | _EVERYONES | _starts(*_EVERYONES) | {"be woken later"}
_BOS = {"act for bo", "read bos", "see that bo enrolled"}
_LILIS = {"act for lili", "read lilis", "see that lili enrolled"}
MAIN = {
    "cut off, carried on where it is": NOBODYS,
    "cut off twice": NOBODYS,
    "not moved after all": NOBODYS,
    "cut off and moved": NOBODYS,
    "cut off and moved after a usage limit": NOBODYS,
    "told to report only": ADMINS,
    "moved idle by an admin": ADMINS,
    "moved idle by someone else": _ALL | _BOS | _starts(*_BOS) | {
        "be woken later", "caller token: read as bo", "caller token: read channel", "use a connection of bo's"},
    "moved idle by that person": _ALL | _LILIS | _starts(*_LILIS) | {
        "be woken later", "caller token: read as lili", "use a connection of lili's"},
    "moved idle by canopy": CANOPYS,
    "moved idle, nobody vouched for": UNVOUCHED,
    "moved twice": ADMINS,
    "a late restore": ADMINS,
    "late clones": ADMINS,
    "sent again from Slack": UNVOUCHED,
    "an agent task's follow-up": NOBODYS,
    "asked again by an admin": ADMINS - {"be woken later"},
    "told that a child failed": NEWS,
    "told that a child asks": NEWS,
    "told a child's report": NEWS,
    "told of an approval": NEWS,
}
#: What the first turn itself may no longer do: what it set up would run without its limit, and its caller token read
#: sessions its own login may not.
NO_MORE = {"set up a schedule", *_THE_AGENTS, *_starts(*_THE_AGENTS)}


def _allowed(route, turn, x) -> set[str]:
    """Allowed before AND to the first turn. Beside that it reads the conversation it runs in, as before; and a caller
    token reads nothing where the two would read as two different people."""
    allowed = MAIN[route] & (FIRST - NO_MORE)
    if turn.chat_session_id == x["own"].pk:
        allowed |= MAIN[route] & {"read own", "caller token: read own"}
    if "caller token: read as login" not in allowed:
        allowed -= _THE_AGENTS
    return allowed


@pytest.mark.parametrize("route", ROUTES)
def test_it_may_do_what_it_could_and_the_first_one_may_and_no_more(x, route):
    turn = ROUTES[route](x)
    assert turn.pk != x["run"].pk and turn_asker.limit_of(turn) == x["lili"].pk
    may = _may(x, turn)
    assert may == _allowed(route, turn, x)
    assert may <= MAIN[route]


def test_the_first_one_keeps_all_but_what_ran_without_its_limit(x):
    assert _may(x, x["run"]) == FIRST - NO_MORE


# --- what it may change, and what it starts over MCP or in a lower role ------------------------

def _does(x, turn, role="") -> set[str]:
    """What a request inside `turn` may change or start, in the lower `role` if one is named, each as one line."""
    agent, turn = x["trellis"], set_running(turn, x)
    agent.runner_assignments.get_or_create(runner=x["box"], defaults={"rank": 0})
    project = AgentProject.objects.create(agent=agent, name="p", handle=f"p{uuid.uuid4().hex[:8]}", workspace=x["ws"])
    bearer = turn_agent_tokens.issue(turn, x["box"])["token"]
    send = {"content_type": "application/json", "HTTP_AUTHORIZATION": f"Bearer {bearer}"}
    if role:
        send["HTTP_X_CANOPY_ACTS_AS"] = role

    def post(path, **data):
        return Client().post(path, data, **send).status_code in (200, 201)

    def dispatch(**data):
        return Client().post("/api/harness/turns/", {
            "agent_slug": "trellis", "origin": "api", "prompt": "go", "idempotency_key": uuid.uuid4().hex,
            "ownership": "managed", **data}, **send)

    may = set()
    if post("/api/agents/", slug="trellis", name=agent.name, description=uuid.uuid4().hex):
        may.add("change the agent")
    if post("/api/agents/", slug=f"a{uuid.uuid4().hex[:8]}", name="New"):
        may.add("create an agent")
    for name, box in (("its own machine", x["box"]), ("another machine", x["b2"])):
        if dispatch(runner_id=str(box.pk)).status_code == 201:
            may.add(f"choose {name}")
    if dispatch(turn_mode="auto").status_code == 201:
        may.add("start work unreviewed")
    if dispatch(reads_for=x["bo"].email).status_code == 201:
        may.add("start work for bo")
    if dispatch(approved="this").status_code == 201:
        may.add("pass on a yes")
    if post(f"/api/agents/trellis/projects/{project.handle}/checkins/", name="c", lead_email=x["owner"].email,
            cron="0 9 * * 1"):
        may.add("set up a check-in")
    if post("/api/agents/trellis/schedules/", name=uuid.uuid4().hex, cron="0 9 * * *", prompt="go", timezone="UTC"):
        may.add("set up a schedule")
    login = _login_of(x, turn)
    if role:
        role_cap.apply(login, role)
    may |= {f"mail {n}" for n in _mails(login, x)}
    may |= {f"read {n}" for n in SESSIONS if Client().get(
        f"/api/canopy-sessions/{x[n].pk}?full=true", HTTP_AUTHORIZATION=f"Bearer {bearer}",
        **({"HTTP_X_CANOPY_ACTS_AS": role} if role else {})).status_code == 200}
    started, _ = services.enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex, prompt="go",
        initiator=who.for_user(login, via="mcp", assurance=who.PAT))
    return may | {f"what it starts: {line}" for line in _may(x, started, starts=False)}


#: What any of them could, and all it could in a lower role, where the limit did not hold the first one either.
_ANYONES = {"create an agent", "set up a schedule", "mail lili", "mail bo", "read channel", "read others_child", "read own",
            *_starts(*_ANY, *_THE_AGENTS, "caller token: read as login")}
_LOGINS = {"change the agent", "choose its own machine"}
#: With the agent's login an owner of the workspace.
_OWNING = {"choose another machine", "start work unreviewed"}
FIRST_DOES = (_LOGINS | {"create an agent", "set up a schedule", "mail lili", "read lilis"}
              | {line for line in FIRST if line.startswith("what it starts")})
MAIN_DOES = {
    "asked again by an admin": _LOGINS | _OWNING | {"read lilis", "read bos", "pass on a yes"},
    "late clones": {"change the agent"} | _OWNING | {"read lilis", "read bos"},
    "moved idle by canopy": _LOGINS | {"start work for bo"} | _starts(*_EVERYONES),
    "moved idle by someone else": {"read bos"},
    "moved idle by that person": {"read lilis"},
    **{r: _LOGINS | {"read lilis", "read bos"} for r, could in MAIN.items() if could is NEWS},
    **{r: _LOGINS for r, could in MAIN.items() if could in (NOBODYS, UNVOUCHED)},
}
MAIN_DOES = {r: _ANYONES | MAIN_DOES.get(r, _LOGINS | _OWNING | {"read lilis", "read bos"}) for r in ROUTES}
#: Made by a turn with a limit, each would go on without it.
NEVER = {"create an agent", "set up a schedule", "set up a check-in", *_starts(*_THE_AGENTS)}


@pytest.mark.parametrize("route", ROUTES)
def test_it_changes_and_starts_what_it_could_and_the_first_one_may_and_no_more(x, route):
    turn = ROUTES[route](x)
    does = _does(x, turn)
    assert does - {"read own"} == (MAIN_DOES[route] & FIRST_DOES) - NEVER
    assert does <= MAIN_DOES[route]


@pytest.mark.parametrize("route", ["the first one", "cut off twice", "moved idle by an admin", "moved idle by someone else"])
@pytest.mark.parametrize("role", ["", "editor"])
def test_neither_the_agents_own_rights_nor_a_lower_role_lift_it(x, route, role):
    WorkspaceMembership.objects.filter(user=x["login"]).update(role=WorkspaceMembership.OWNER)
    does = _does(x, x["run"] if route == "the first one" else ROUTES[route](x), role)
    starts = _starts("caller token: read as login", "mail lili")
    if role:
        assert does - {"read own"} == {"mail lili"} | starts
        return
    could = (FIRST_DOES if route == "the first one" else MAIN_DOES[route] & FIRST_DOES) - NEVER
    assert does - {"read own"} == could | (_OWNING if "change the agent" in could else set())


# --- the limit itself --------------------------------------------------------------------------

@pytest.mark.parametrize("stamp", [None, {}, "x", {"user_id": "7"}, {"user_id": True}])
def test_a_limit_that_cannot_be_read_is_nobodys(x, stamp):
    cut = _end(x["run"], Turn.FAILED)
    Turn.objects.filter(pk=cut.pk).update(origin_ref={**cut.origin_ref, turn_asker.READS_FOR: stamp})
    cut.refresh_from_db()
    for turn in (cut, carry_on.after_cut_off(x["s"], cut, ref={})):
        may = _may(x, turn)
        assert not {line for line in may if "mail" in line or "enrolled" in line or line.endswith(("lilis", "bos"))}


def test_a_callers_copy_neither_sets_nor_changes_it(x):
    cut, bos = _end(x["run"], Turn.FAILED), {turn_asker.LIMITED_TO: {"user_id": x["bo"].pk}}
    assert turn_asker.limit_of(carry_on.after_cut_off(x["s"], cut, ref=bos)) == x["lili"].pk
    Turn.objects.filter(pk=cut.pk).update(origin_ref={})
    cut.refresh_from_db()
    plain = carry_on.where_it_is(x["s"], source="b", turn=cut, question=None, key="2")
    assert turn_asker.limit_of(plain) is None


def test_a_run_of_another_session_under_the_same_name_is_not_its(x):
    other = Session.objects.create(workspace=x["ws"], origin=Session.ORIGIN_RUNNER, agent=x["trellis"])
    Turn.objects.create(agent=x["trellis"], origin=Turn.ORIGIN_API, idempotency_key="o", status=Turn.DONE,
                        session_key="k", claimed_by=x["box"], canopy_session=other,
                        origin_ref={turn_asker.READS_FOR: {"user_id": x["bo"].pk}})
    assert turn_asker.limit_of(_idle(x)) == x["lili"].pk


def test_a_session_with_no_limit_moves_as_it_did(x):
    Turn.objects.filter(pk=x["run"].pk).update(origin_ref={})
    turn = _idle(x)
    assert turn_asker.limit_of(turn) is None and turn_asker.accountable_person(turn) == x["owner"]


@pytest.mark.parametrize("route", ["the first one", "moved idle by an admin", "moved idle by canopy"])
def test_it_changes_and_starts_no_schedule(x, route):
    row = AgentSchedule.objects.create(agent=x["trellis"], name="weekly", prompt="go", cron="0 9 * * 1",
                                       created_by=x["owner"])
    turn = set_running(x["run"] if route == "the first one" else ROUTES[route](x), x)
    bearer = turn_agent_tokens.issue(turn, x["box"])["token"]
    at, auth = f"/api/agents/trellis/schedules/{row.pk}", {"HTTP_AUTHORIZATION": f"Bearer {bearer}"}
    trigger = {"kind": "cron", "name": "t", "cron": "0 9 * * *", "prompt": "go", "timezone": "UTC"}
    for answer in (
            _schedules(x, bearer),
            Client().post("/api/agents/trellis/triggers/", trigger, content_type="application/json", **auth),
            Client().patch(at, {"prompt": "other"}, content_type="application/json", **auth),
            Client().post(f"{at}/run-now", {"ownership": "managed"}, content_type="application/json", **auth),
            Client().delete(at, **auth)):
        assert answer.status_code == 403 and "one person's sessions" in str(answer.json()), answer.content
    row.refresh_from_db()
    assert row.prompt == "go" and AgentSchedule.objects.count() == 1


def test_a_turn_with_no_limit_still_sets_one_up(x):
    plain = Turn.objects.create(agent=x["trellis"], origin=Turn.ORIGIN_CANOPY_SCHEDULER, idempotency_key="p",
                                initiator_kind=who.SYSTEM, initiator_via="schedule", initiator_assurance=who.INTERNAL)
    _end(x["run"])
    bearer = turn_agent_tokens.issue(set_running(plain, x), x["box"])["token"]
    assert _schedules(x, bearer).status_code == 201
