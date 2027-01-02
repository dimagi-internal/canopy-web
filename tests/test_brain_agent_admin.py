"""An admin AGENT manages a workspace's learning, by the one rule every management route asks (`brain.actor.of`).

dimagi → connect. `cee` is an agent whose own login holds admin in connect; `dee`'s login is only an editor there. A
management route answers cee's own login inside its own running turn when the person the turn answers to (its asker,
or the schedule's creator) manages connect's learning too; it refuses dee, cee working for someone who does not manage
there, cee's stored token, and a learning run's own turn (a run never widens itself). A person's own choices
(`/api/me/learning/…`), reporting lines and the manager leg stay the person's. Every write names the agent, its turn
and its person."""
from __future__ import annotations

import uuid

import pytest
from asgiref.sync import async_to_sync
from django.test import Client
from django.utils import timezone
from fastmcp.exceptions import ToolError

from apps.agents.models import Agent, AgentProject
from apps.brain import registry, sources
from apps.brain.models import (
    BrainCapability,
    BrainOutput,
    BrainRun,
    BrainRunArtifact,
    BrainTarget,
    LearningConsent,
    WorkspaceLearningReads,
)
from apps.canopy_sessions.models import Message, Session, SessionParticipant
from apps.events.models import Event, SettingChange
from apps.harness import act_as, turn_agent_tokens
from apps.harness.models import Runner, RunnerAssignment, Turn, TurnAgentToken
from apps.mcp import api_tools
from apps.mcp.server import mcp
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.brain_world import aim, member, reads, user
from tests.fixtures.built_once import built_once
from tests.fixtures.mcp_calls import as_token as _mcp_as
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_headers, pat_token

pytestmark = pytest.mark.django_db
J = "application/json"


@built_once
def w():
    registry.ensure_builtin()
    registry.ensure_learners()
    p = {n: user(n) for n in ("jj", "connect_admin", "connect_editor", "alice", "bob")}
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=p["jj"])
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=p["jj"], parent=dimagi)
    member(p["jj"], dimagi, M.OWNER)
    member(p["connect_admin"], connect, M.ADMIN)
    member(p["connect_editor"], connect)
    for u in (p["alice"], p["bob"]):
        member(u, connect)
        LearningConsent.objects.create(user=u, classes=["system", "project"])
    cee_login, dee_login = user("cee_login"), user("dee_login")
    member(cee_login, connect, M.ADMIN)
    member(dee_login, connect)
    cee = Agent.objects.create(slug="cee", name="Cee", owner=p["connect_admin"], workspace=connect, user=cee_login)
    dee = Agent.objects.create(slug="dee", name="Dee", owner=p["connect_admin"], workspace=connect, user=dee_login)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=p["jj"], workspace=dimagi)
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=p["connect_admin"], workspace=connect,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    for a in (cee, dee):
        RunnerAssignment.objects.create(agent=a, runner=box, rank=0)
    s = Session.objects.create(workspace=connect, created_by=p["alice"], origin=Session.ORIGIN_WEB, title="work")
    SessionParticipant.objects.create(session=s, user=p["bob"])
    Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext="the runner idles",
                           author={"user_id": p["alice"].pk})
    sources.for_session(s)
    system = BrainCapability.objects.get(slug="system-learning")
    registry.update(system, by=p["jj"], operators=[ada], entry="/canopy:brain-learn", enabled=True)
    reads(connect)
    target = aim(system, connect, by=p["jj"])
    finding = BrainOutput.objects.create(capability=system, kind="finding", workspace=connect, subject_type="system",
                                         subject="connect", title="connect finding")
    run = BrainRun.objects.create(capability=system, subject_type="system", subject="connect", purpose="improve",
                                  state=BrainRun.DONE, scope="connect")
    flag = BrainRunArtifact.objects.create(run=run, kind="pr", ref="https://x/pr/1", workspace=connect,
                                           owner=p["jj"], state=BrainRunArtifact.FLAGGED, changed_at=timezone.now())
    own = Session.objects.create(workspace=connect, created_by=cee_login, origin=Session.ORIGIN_WEB, title="mine")
    return {**p, "dimagi": dimagi, "connect": connect, "cee": cee, "dee": dee, "ada": ada, "box": box, "session": s,
            "own_session": own, "system": system, "target": target, "finding": finding, "flag": flag}


def _turn(w, agent, by, *, kind="user", via="chat", assurance="session", **kw):
    return asked_turn(by, agent=agent, prompt="set up learning", status=Turn.RUNNING, claimed_by=w["box"],
                      initiator_kind=kind, initiator_via=via, initiator_assurance=assurance, **kw)


def _login(w, agent="cee", by="connect_admin", **kw) -> str:
    """The per-turn login of a running turn of `agent`, asked for by `by`."""
    return turn_agent_tokens.issue(_turn(w, w[agent], w[by], **kw), w["box"])["token"]


def _run_login(w) -> str:
    """The per-turn login of a learning run's own turn (its conversation stamped `brain_run`)."""
    run = BrainRun.objects.create(capability=w["system"], subject_type="system", subject="connect", purpose="improve",
                                  state=BrainRun.OPEN, scope="connect")
    conv = Session.objects.create(workspace=w["connect"], agent=w["cee"], origin=Session.ORIGIN_WEB,
                                  metadata={"brain_run": run.pk})
    turn = _turn(w, None, w["connect_admin"], kind="system", via="brain-run", assurance="internal",
                 chat_session=conv)
    return turn_agent_tokens.issue(turn, w["box"])["token"]


# ---- every management route: (method, path, body, success status) -------------------------------------------

def _routes(w):
    t, f, o = w["target"].pk, w["flag"].pk, w["finding"].pk
    return {
        "set_learning_reads": ("put", "/api/w/connect/brain/learning-reads", {"on": False}, 200),
        "configure_learner": ("patch", "/api/w/connect/brain/learners/project-learning/",
                              {"operators": ["cee"], "entry": "/canopy:brain-learn", "enabled": True}, 200),
        "add_learning_target": ("post", "/api/w/connect/brain/targets",
                                {"learner": "system-learning", "workspace": "connect", "cron": "0 7 * * *"}, 200),
        "remove_learning_target": ("delete", f"/api/w/connect/brain/targets/{t}", None, 204),
        "run_learning_target": ("post", f"/api/w/connect/brain/targets/{t}/runs", {}, 200),
        "set_target_budget": ("patch", f"/api/w/connect/brain/targets/{t}/budget", {"max_sources_per_run": 3}, 200),
        "set_output_status": ("post", f"/api/w/connect/brain/outputs/{o}/status", {"status": "accepted"}, 200),
        "acknowledge_learning_flag": ("post", f"/api/w/connect/brain/flags/{f}/acknowledge", {}, 204),
        "brain_state": ("get", "/api/w/connect/brain/state", None, 200),
        "brain_state_links": ("get", "/api/w/connect/brain/state/links", None, 200),
        "brain_state_runs": ("get", "/api/w/connect/brain/state/runs", None, 200),
        "why_not_read": ("get", f"/api/w/connect/brain/why/{w['own_session'].pk}?learner=system-learning", None, 200),
    }


ROUTE_NAMES = ("set_learning_reads", "configure_learner", "add_learning_target", "remove_learning_target",
               "run_learning_target", "set_target_budget", "set_output_status", "acknowledge_learning_flag",
               "brain_state", "brain_state_links", "brain_state_runs", "why_not_read")


def _call(w, name, token):
    method, path, body, _ok = _routes(w)[name]
    if name == "add_learning_target":
        w["target"].schedule.delete()                               # free the slot so the add can succeed
        assert not BrainTarget.objects.exists()
    kw = {"data": body, "content_type": J} if body is not None else {}
    return getattr(Client(), method)(path, **kw, **bearer_headers(token))


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_an_admin_agent_in_its_own_turn_manages(w, name):
    r = _call(w, name, _login(w))
    assert r.status_code == _routes(w)[name][3], (name, r.status_code, r.content[:300])


def _laptop_login(w, *, held=True) -> str:
    """cee on a laptop: its turn closed when the session started (DONE), the session goes on."""
    from apps.canopy_sessions.models import RunnerBinding  # noqa: PLC0415
    laptop = Runner.objects.create(name="mbp", kind=Runner.EMDASH, owner=w["connect_admin"], workspace=w["connect"],
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    session = Session.objects.create(workspace=w["connect"], agent=w["cee"], status=Session.ACTIVE)
    if held:
        RunnerBinding.objects.create(session=session, runner=laptop, session_key="k1")
    turn = Turn.objects.create(agent=None, chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                               prompt="set up learning", idempotency_key=uuid.uuid4().hex, status=Turn.DONE,
                               claimed_by=laptop, initiator_kind="user", initiator_via="chat",
                               initiator_assurance="session", initiator_user=w["connect_admin"])
    return turn_agent_tokens.issue_for_session(turn, laptop, session)["token"]


def test_an_admin_agent_on_a_laptop_manages_while_its_session_is_held(w):
    """The laptop turn is DONE seconds after it starts; its session login still serves it (ada's T112)."""
    name = "set_learning_reads"
    r = _call(w, name, _laptop_login(w))
    assert r.status_code == _routes(w)[name][3], r.content[:300]


def test_a_laptop_login_whose_session_is_not_held_manages_nothing(w):
    r = _call(w, "set_learning_reads", _laptop_login(w, held=False))
    assert r.status_code == 403, r.content[:300]


def _laptop_mail_login(w, *, by="connect_admin", key="c-mail-1"):
    """cee on a laptop, started by an email: the turn is filed on the mail thread's conversation, while the session its
    runner opened is another row, bound under the turn's session key. Returns (token, laptop, the thread)."""
    from apps.canopy_sessions.models import RunnerBinding  # noqa: PLC0415
    laptop = Runner.objects.create(name="mbp", kind=Runner.EMDASH, owner=w["connect_admin"], workspace=w["connect"],
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    thread = Session.objects.create(workspace=w["connect"], agent=w["cee"], status=Session.ACTIVE)
    opened = Session.objects.create(workspace=w["connect"], agent=w["cee"], status=Session.ACTIVE)
    RunnerBinding.objects.create(session=opened, runner=laptop, session_key=key)
    turn = _mail_turn(w, laptop, thread, by=by, key=key)
    assert turn_agent_tokens.live_session(turn, laptop) == opened
    return turn_agent_tokens.issue_for_session(turn, laptop, opened)["token"], laptop, thread


def _mail_turn(w, laptop, thread, *, by, key):
    return Turn.objects.create(agent=None, chat_session=thread, origin=Turn.ORIGIN_EMAIL, prompt="/cee:turn",
                               idempotency_key=uuid.uuid4().hex, status=Turn.DONE, claimed_by=laptop, session_key=key,
                               initiator_kind="user", initiator_via="email", initiator_assurance="dmarc",
                               initiator_user=w[by])


def test_an_admin_agent_started_by_an_email_on_a_laptop_manages(w):
    token, _, _ = _laptop_mail_login(w)
    r = _call(w, "set_learning_reads", token)
    assert r.status_code == _routes(w)["set_learning_reads"][3], r.content[:300]


def test_an_emailed_laptop_session_answers_to_whoever_wrote_last(w):
    """A later message that drove the same session, from someone who does not manage here, is who it answers to; one
    in the same thread that another session ran is not this session's."""
    token, laptop, thread = _laptop_mail_login(w)
    _mail_turn(w, laptop, thread, by="connect_editor", key="another-session")
    assert _call(w, "set_learning_reads", token).status_code == 200
    _mail_turn(w, laptop, thread, by="connect_editor", key="c-mail-1")
    assert _call(w, "set_learning_reads", token).status_code == 403


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_a_non_admin_agent_is_refused(w, name):
    r = _call(w, name, _login(w, agent="dee"))
    assert r.status_code in (403, 404), (name, r.status_code, r.content[:300])


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_an_admin_agent_working_for_someone_who_does_not_manage_is_refused(w, name):
    r = _call(w, name, _login(w, by="connect_editor"))
    assert r.status_code in (403, 404), (name, r.status_code, r.content[:300])


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_a_learning_runs_own_turn_may_manage_nothing(w, name):
    r = _call(w, name, _run_login(w))
    assert r.status_code == 403, (name, r.status_code, r.content[:300])
    assert "learning run" in r.json()["title"]


def test_a_learning_run_is_told_why_it_may_not_open_a_finding(w):
    """The same words for a finding there is and one there is not; the agent's ordinary turn opens it."""
    url, token = "/api/w/connect/brain/outputs/{}", _run_login(w)
    there, missing = (Client().get(url.format(pk), **bearer_headers(token)) for pk in (w["finding"].pk, 987654))
    assert there.status_code == missing.status_code == 403, (there.content[:300], missing.content[:300])
    assert there.json()["detail"] == missing.json()["detail"] and "open_findings" in there.json()["detail"]
    assert Client().get(url.format(w["finding"].pk), **bearer_headers(_login(w))).status_code == 200


@pytest.mark.parametrize("name", ROUTE_NAMES)
def test_an_agents_stored_token_is_refused(w, name):
    r = _call(w, name, pat_token(w["cee"].user))
    assert r.status_code == 403, (name, r.status_code, r.content[:300])


def test_an_agent_with_no_person_behind_its_turn_manages_nothing(w):
    token = _login(w, kind="agent", via="dispatch", assurance="internal")
    r = _call(w, "set_learning_reads", token)
    assert r.status_code == 403
    assert b"No person answers for this turn" in r.content     # told what to change, never who


def test_a_turn_nobody_answers_for_is_told_why_it_sees_no_findings(w):
    """The list and one finding say the reason and who can fix it, whether or not there is such a finding."""
    token = _login(w, kind="agent", via="dispatch", assurance="internal")
    url = "/api/w/connect/brain/outputs/"
    for tail in ("", "?status=open", "?status=recheck", "?subject_type=system", str(w["finding"].pk), "987654"):
        r = Client().get(url + tail, **bearer_headers(token))
        assert r.status_code == 403, (tail, r.status_code, r.content[:300])
        assert "No person answers for this turn" in r.json()["title"] and "owner or admin" in r.json()["detail"]


def test_a_turn_nobody_answers_for_still_reads_what_its_login_may(w):
    """Only a turn that could see NOTHING is refused: a filter that matches none of what it reads is an empty list."""
    project = AgentProject.objects.create(agent=w["cee"], ext_id="P1", name="Supply", handle="supply")
    learner = BrainCapability.objects.get(slug="project-learning")
    out = BrainOutput.objects.create(capability=learner, kind="finding", workspace=w["connect"],
                                     subject_type="project", subject=str(project.pk), title="a project finding")
    headers = bearer_headers(_login(w, kind="agent", via="dispatch", assurance="internal"))
    url = "/api/w/connect/brain/outputs/"
    assert [o["id"] for o in Client().get(url, **headers).json()] == [out.pk]
    assert Client().get(url + str(out.pk), **headers).status_code == 200
    r = Client().get(url + "?subject_type=system", **headers)
    assert r.status_code == 200 and r.json() == []


@pytest.mark.parametrize("word", ["fixed", "Open", "active", "open,accepted"])
def test_an_unknown_status_word_is_refused_with_the_words_there_are(w, word):
    r = Client().get("/api/w/connect/brain/outputs/", {"status": word}, **bearer_headers(_login(w)))
    assert r.status_code == 422, (r.status_code, r.content[:300])
    for known in ("open", "accepted", "dismissed", "done", "duplicate", "live", "closed", "recheck"):
        assert known in r.json()["detail"]
        assert Client().get("/api/w/connect/brain/outputs/", {"status": known},
                            **bearer_headers(_login(w))).status_code == 200


def _stored(w, agent):
    return pat_token(w[agent].user)


@pytest.mark.parametrize("who,says", [
    (_run_login, "learning run"),
    (lambda w: _stored(w, "cee"), "stored token"),
    (lambda w: _login(w, by="connect_editor"), "the person this turn answers to"),
    (lambda w: _login(w, "dee"), "dee's own login"),
])
def test_an_agent_that_could_see_nothing_is_told_why(w, who, says):
    headers = bearer_headers(who(w))
    url = "/api/w/connect/brain/outputs/"
    for tail in ("", "?status=open", "?subject_type=system", str(w["finding"].pk), "987654"):
        r = Client().get(url + tail, **headers)
        assert r.status_code == 403, (tail, r.status_code, r.content[:300])
        assert says in r.json()["title"] + r.json()["detail"], r.json()
        assert "@" not in r.content.decode(), "told what to change, never who"


def test_those_agents_still_read_what_their_login_may(w):
    project = AgentProject.objects.create(agent=w["cee"], ext_id="P1", name="Supply", handle="supply")
    learner = BrainCapability.objects.get(slug="project-learning")
    out = BrainOutput.objects.create(capability=learner, kind="finding", workspace=w["connect"],
                                     subject_type="project", subject=str(project.pk), title="a project finding")
    for token in (_stored(w, "cee"), _login(w, by="connect_editor"), _run_login(w)):
        r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(token))
        assert r.status_code == 200 and [o["id"] for o in r.json()] == [out.pk]


def test_an_empty_list_stays_one_where_there_is_nothing_and_for_a_person(w):
    """An admin agent where nothing was learned, and a person who may see none, are not refused."""
    BrainOutput.objects.all().delete()
    for token in (_login(w), pat_token(w["bob"])):
        r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(token))
        assert r.status_code == 200 and r.json() == []


def test_an_unknown_subject_type_is_refused_with_the_ones_there_are(w):
    headers = bearer_headers(_login(w))
    for word in ("workspace", "System", "projects"):
        r = Client().get("/api/w/connect/brain/outputs/", {"subject_type": word}, **headers)
        assert r.status_code == 422, (word, r.content[:300])
        assert all(known in r.json()["detail"] for known in ("person", "project", "group", "agent", "system"))
    for known in ("person", "project", "group", "agent", "system"):
        assert Client().get("/api/w/connect/brain/outputs/", {"subject_type": known}, **headers).status_code == 200


def test_every_subject_a_learner_is_registered_with_may_be_asked_for():
    from apps.brain.models import SUBJECT_TYPES

    registry.ensure_builtin()
    registry.ensure_learners()
    assert set(BrainCapability.objects.values_list("subject_type", flat=True)) <= set(SUBJECT_TYPES)


def test_a_held_laptop_session_manages_between_the_persons_messages(w):
    """The person's message finished but their laptop session is still held: the agent still answers to them,
    sees what they see and manages; released, it does neither."""
    from apps.canopy_sessions.models import RunnerBinding

    laptop = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, owner=w["connect_admin"],
                                   workspace=w["connect"], last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=w["cee"], runner=laptop, rank=0)
    conv = Session.objects.create(workspace=w["connect"], agent=w["cee"], origin=Session.ORIGIN_WEB,
                                  status=Session.ACTIVE)
    RunnerBinding.objects.create(session=conv, runner=laptop, session_key="cee-chat")
    turn = _turn(w, None, w["connect_admin"], chat_session=conv)
    token = turn_agent_tokens.issue_for_session(turn, laptop, conv)["token"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(token))
    assert [o["title"] for o in r.json()] == ["connect finding"]
    assert [o["may_request_fix"] for o in r.json()] == [False]                  # asking for a fix is the person's own
    assert _call(w, "set_learning_reads", token).status_code == 200
    RunnerBinding.objects.filter(session=conv).update(runner=None)
    assert Client().get("/api/w/connect/brain/outputs/", **bearer_headers(token)).status_code == 403
    assert _call(w, "set_learning_reads", token).status_code == 403


def test_a_scheduled_turn_answers_to_its_schedules_creator(w):
    ok = _login(w, kind="system", via="schedule", assurance="internal")
    assert _call(w, "set_learning_reads", ok).status_code == 200
    no = _login(w, by="connect_editor", kind="system", via="schedule", assurance="internal")
    assert _call(w, "set_learning_reads", no).status_code == 403


def test_a_turn_header_naming_a_run_is_refused_even_for_the_person(w):
    run_login = _run_login(w)
    turn_id = TurnAgentToken.objects.latest("pk").turn_id
    c = Client()
    c.force_login(w["connect_admin"])
    r = c.put("/api/w/connect/brain/learning-reads", {"on": True}, content_type=J, HTTP_X_CANOPY_TURN_ID=str(turn_id))
    assert r.status_code == 403
    assert run_login


# ---- what each write records -----------------------------------------------------------------------------------

def test_a_setting_change_names_the_agent_its_turn_and_its_person(w):
    token = _login(w)
    turn = Turn.objects.latest("created_at")
    assert _call(w, "set_learning_reads", token).status_code == 200
    row = SettingChange.objects.filter(operation="set_learning_reads").latest("pk")
    assert row.actor == w["cee"].user
    assert row.acting == {"by_id": w["cee"].user.pk, "by": w["cee"].user.email, "agent": "cee",
                          "turn": str(turn.pk), "for_id": w["connect_admin"].pk, "for": "connect_admin@dimagi.com"}
    assert row.summary.startswith("cee for connect_admin@dimagi.com set learning reads")
    c = Client()
    c.force_login(w["connect_admin"])
    changes = c.get("/api/w/connect/brain/state").json()["learning_reads"]["changes"]
    assert changes[0]["by"] == "cee for connect_admin@dimagi.com"           # the page: by <agent> for <person>


def test_a_learner_nobody_answers_for_becomes_the_persons_never_the_agents(w):
    assert _call(w, "configure_learner", _login(w)).status_code == 200
    cap = BrainCapability.objects.get(slug="project-learning")
    assert cap.enabled and list(cap.operators.all()) == [w["cee"]]
    assert registry.accountable(cap) == w["connect_admin"]


def test_status_run_now_and_flags_are_events_naming_the_agent(w):
    token = _login(w)
    assert _call(w, "set_output_status", token).status_code == 200
    ev = Event.objects.filter(source="brain.output", kind="output.status").latest("pk")
    assert ev.payload["agent"] == "cee" and ev.payload["for"] == "connect_admin@dimagi.com"
    assert _call(w, "acknowledge_learning_flag", token).status_code == 204
    ev = Event.objects.filter(source="brain.manage", kind="flag.acknowledged").latest("pk")
    assert ev.payload["agent"] == "cee" and ev.payload["for_id"] == w["connect_admin"].pk


def test_the_system_findings_list_opens_to_the_admin_agent(w):
    r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(_login(w)))
    assert [(o["title"], o["may_set_status"]) for o in r.json()] == [("connect finding", True)]
    r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(_login(w, agent="dee")))
    assert r.status_code == 403 and "connect finding" not in r.content.decode()
    r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(_login(w, by="connect_editor")))
    assert r.status_code == 403 and "connect finding" not in r.content.decode()


def test_a_system_learner_narrowed_to_canopy_admins_is_not_listed_to_the_admin_agent(w):
    BrainCapability.objects.filter(pk=w["system"].pk).update(audience=["canopy_admins"])
    r = Client().get("/api/w/connect/brain/outputs/", **bearer_headers(_login(w)))
    assert r.status_code == 200 and r.json() == []


# ---- a project's own people --------------------------------------------------------------------------------------

@pytest.fixture()
def pw(w):
    project = AgentProject.objects.create(workspace=w["connect"], handle="relay", name="Relay",
                                          visibility=AgentProject.WORKSPACE, owner_user=w["alice"])
    learner = BrainCapability.objects.get(slug="project-learning")
    registry.update(learner, by=w["connect_admin"], operators=[w["cee"]], entry="/canopy:brain-learn", enabled=True)
    return {**w, "project": project, "learner": learner}


def test_a_projects_lead_and_an_agent_working_for_them_manage_its_targets(pw):
    c = Client()
    c.force_login(pw["alice"])                                         # the project's lead, an editor of connect
    r = c.post("/api/w/connect/brain/targets", {"learner": "project-learning", "project": "relay"}, content_type=J)
    assert r.status_code == 200, r.content
    tid = r.json()["id"]
    assert c.patch(f"/api/w/connect/brain/targets/{tid}/budget", {"max_outputs_per_run": 2},
                   content_type=J).status_code == 200
    # Not the workspace's: a workspace target stays its managers'.
    r = c.post("/api/w/connect/brain/targets", {"learner": "system-learning"}, content_type=J)
    assert r.status_code == 403
    # An agent working for the lead: only once it is one of the project's member agents.
    token = _login(pw, agent="dee", by="alice")
    path = f"/api/w/connect/brain/targets/{tid}/budget"
    assert Client().patch(path, {"max_outputs_per_run": 1}, content_type=J,
                          **bearer_headers(token)).status_code == 403
    pw["project"].member_agents.add(pw["dee"])
    assert Client().patch(path, {"max_outputs_per_run": 1}, content_type=J,
                          **bearer_headers(token)).status_code == 200
    # Working for someone who is not the project's lead or admin: refused.
    other = _login(pw, agent="dee", by="bob")
    assert Client().patch(path, {"max_outputs_per_run": 1}, content_type=J,
                          **bearer_headers(other)).status_code == 403


def test_an_agent_working_for_a_projects_lead_sets_a_project_findings_status(pw):
    out = BrainOutput.objects.create(capability=pw["learner"], kind="finding", workspace=pw["connect"],
                                     subject_type="project", subject=str(pw["project"].pk), title="relay finding")
    path = f"/api/w/connect/brain/outputs/{out.pk}/status"
    token = _login(pw, agent="dee", by="alice")
    assert Client().post(path, {"status": "done"}, content_type=J, **bearer_headers(token)).status_code == 403
    pw["project"].member_agents.add(pw["dee"])
    r = Client().post(path, {"status": "done"}, content_type=J, **bearer_headers(token))
    assert r.status_code == 422 and "reference" in r.json()["detail"]        # an agent says what fixed it
    pr = "https://github.com/acme/relay/pull/7"
    r = Client().post(path, {"status": "done", "refs": [pr], **PROOF}, content_type=J, **bearer_headers(token))
    assert r.status_code == 200, r.content
    assert r.json()["fix_refs"] == [{"kind": "pr", "url": pr}]
    out.refresh_from_db()
    assert out.status == "done" and out.status_by == pw["dee"].user
    for back in ("open", "accepted"):                                  # an agent that undoes a fix says what it saw
        for why in ({}, {"why": "  "}):
            r = Client().post(path, {"status": back, **why}, content_type=J, **bearer_headers(token))
            assert r.status_code == 422 and "did not hold" in r.json()["detail"]
    r = Client().post(path, {"status": "accepted", "why": "It failed again today."}, content_type=J, **bearer_headers(token))
    assert r.status_code == 200 and r.json()["reopened_why"] == "It failed again today."
    r = Client().post(path, {"status": "open"}, content_type=J, **bearer_headers(token))
    assert r.status_code == 200                                        # not done: no fix to speak of
    other = _login(pw, agent="dee", by="bob")                          # bob reads the project but leads nothing
    assert Client().post(path, {"status": "open"}, content_type=J, **bearer_headers(other)).status_code == 403


# ---- what stays the person's ---------------------------------------------------------------------------------

@pytest.mark.parametrize("method, path, body", [
    ("get", "/api/me/learning/", None),
    ("put", "/api/me/learning/", {"classes": ["project"]}),
    ("delete", "/api/me/learning/", None),
    ("get", "/api/me/learning/disclosure/", None),
    ("get", "/api/me/learning/removed/", None),
    ("get", "/api/brain/workspaces/connect/reporting/", None),
    ("put", "/api/brain/workspaces/connect/reporting/", {"person": "alice@dimagi.com", "manager": "bob@dimagi.com"}),
])
def test_a_persons_own_choices_and_reporting_lines_stay_the_persons(w, method, path, body):
    kw = {"data": body, "content_type": J} if body is not None else {}
    r = getattr(Client(), method)(path, **kw, **bearer_headers(_login(w)))
    assert r.status_code == 403, (path, r.status_code)


def test_capability_registration_stays_a_canopy_admins(w):
    r = Client().post("/api/brain/capabilities/", {"slug": "xx", "name": "x", "purpose_class": "system",
                                                    "purposes": ["improve"]}, content_type=J,
                      **bearer_headers(_login(w)))
    assert r.status_code == 403


# ---- MCP: the same routes, the same rule ---------------------------------------------------------------------


def test_the_management_routes_are_mcp_tools_and_the_persons_choices_are_not():
    for name in ROUTE_NAMES:
        assert name not in api_tools.EXCLUDED, name
    for name in ("get_my_learning", "set_my_learning", "exclude_my_session", "set_reporting", "list_reporting"):
        assert name in api_tools.EXCLUDED, name


def test_an_admin_agent_turns_learning_reads_on_over_mcp(w):
    reads(w["connect"], None)
    with _mcp_as(_login(w)):
        async_to_sync(mcp.call_tool)("set_learning_reads", {"workspace": "connect", "on": True})
    assert WorkspaceLearningReads.objects.get(workspace_id="connect").on is True
    row = SettingChange.objects.filter(operation="set_learning_reads").latest("pk")
    assert row.via == "mcp" and row.acting["agent"] == "cee"
    with _mcp_as(_login(w, agent="dee")), pytest.raises(ToolError):
        async_to_sync(mcp.call_tool)("set_learning_reads", {"workspace": "connect", "on": False})
    with _mcp_as(_run_login(w)), pytest.raises(ToolError, match="learning run"):
        async_to_sync(mcp.call_tool)("set_learning_reads", {"workspace": "connect", "on": False})
    assert WorkspaceLearningReads.objects.get(workspace_id="connect").on is True


def test_a_person_over_mcp_and_an_act_as_permission_are_still_refused(w):
    c_pat = pat_token(w["connect_admin"])
    with _mcp_as(c_pat), pytest.raises(ToolError):
        async_to_sync(mcp.call_tool)("set_learning_reads", {"workspace": "connect", "on": False})
    for path in ("/api/w/connect/brain/learning-reads", "/api/w/connect/brain/targets/1/runs",
                 "/api/w/connect/brain/outputs/1/status", "/api/w/connect/brain/state"):
        assert act_as.route_refusal("POST", path, "write", is_tool=True) is not None, path


def test_an_admin_agent_aims_a_learner_over_mcp(w):
    """`add_learning_target`'s own `workspace` (where to aim) is also the tool's routing argument, so the MCP call
    reaches the unpinned `/api/brain/targets`: the body's workspace is then where it acts, by the same rule."""
    w["target"].schedule.delete()
    with _mcp_as(_login(w)):
        async_to_sync(mcp.call_tool)("add_learning_target", {"learner": "system-learning", "workspace": "connect"})
    t = BrainTarget.objects.get()
    assert t.workspace_id == "connect"
    t.schedule.delete()
    with _mcp_as(_login(w, agent="dee")), pytest.raises(ToolError):
        async_to_sync(mcp.call_tool)("add_learning_target", {"learner": "system-learning", "workspace": "connect"})
    with _mcp_as(_run_login(w)), pytest.raises(ToolError, match="learning run"):
        async_to_sync(mcp.call_tool)("add_learning_target", {"learner": "system-learning", "workspace": "connect"})
    with _mcp_as(_login(w)), pytest.raises(ToolError, match="name the workspace"):
        async_to_sync(mcp.call_tool)("add_learning_target", {"learner": "system-learning"})
    assert not BrainTarget.objects.exists()


# ---- an admin opts people in --------------------------------------------------------------------------------------

def test_an_admin_agent_opts_in_everyone_who_already_agreed_over_mcp(w):
    LearningConsent.objects.filter(user=w["bob"]).update(classes=["individual"])
    carol = user("carol")
    member(carol, w["connect"])                                         # agreed to nothing: left alone
    with _mcp_as(_login(w)):
        async_to_sync(mcp.call_tool)("opt_people_in", {"workspace": "connect", "classes": ["system", "project"],
                                                       "already_agreed": True})
    assert LearningConsent.objects.get(user=w["bob"], revoked_at=None).classes == ["individual", "project", "system"]
    assert not LearningConsent.objects.filter(user=carol).exists()
    row = SettingChange.objects.filter(operation="opt_people_in").latest("pk")
    assert row.acting["agent"] == "cee"
    bys = [(e.payload or {}).get("by", "") for e in Event.objects.filter(kind="learning.class_added")]
    assert bys and all(b.startswith("cee for ") for b in bys)


def test_an_admin_opts_in_a_named_member_scoped_to_what_they_manage(w):
    carol = user("carol")
    member(carol, w["connect"])
    c = Client()
    c.force_login(w["connect_admin"])
    r = c.post("/api/w/connect/brain/consent", {"classes": ["system"], "people": [carol.email]}, content_type=J)
    assert r.status_code == 200, r.content
    assert r.json() == [{"email": carol.email, "added": ["system"], "classes": ["system"], "refused": ""}]
    row = LearningConsent.objects.get(user=carol)
    assert row.workspaces == ["connect"] and row.include_new is False
    assert [p["email"] for p in c.get("/api/w/connect/brain/consent").json()] == sorted(
        [w["alice"].email, w["bob"].email, carol.email])
    # It only adds; the person still narrows or ends it themselves.
    assert c.post("/api/w/connect/brain/consent", {"classes": ["system"], "people": [carol.email]},
                  content_type=J).json()[0]["added"] == []


def test_opt_in_refuses_a_non_admin_a_learning_run_a_stranger_and_reach_beyond_what_is_managed(w):
    outsider = user("outsider")
    c = Client()
    c.force_login(w["connect_editor"])
    assert c.post("/api/w/connect/brain/consent", {"classes": ["system"], "already_agreed": True},
                  content_type=J).status_code == 403
    r = Client().post("/api/w/connect/brain/consent", {"classes": ["system"], "already_agreed": True},
                      content_type=J, **bearer_headers(_login(w, agent="dee")))
    assert r.status_code == 403
    r = Client().post("/api/w/connect/brain/consent", {"classes": ["system"], "already_agreed": True},
                      content_type=J, **bearer_headers(_run_login(w)))
    assert r.status_code == 403
    c.force_login(w["connect_admin"])
    r = c.post("/api/w/connect/brain/consent", {"classes": ["system"], "people": [outsider.email]}, content_type=J)
    assert r.status_code == 422
    # Alice's consent covers every workspace she is in; once she is in one connect's admin does not manage, it is hers.
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=outsider)
    member(w["alice"], other)
    r = c.post("/api/w/connect/brain/consent", {"classes": ["memory"], "people": [w["alice"].email]}, content_type=J)
    assert r.json()[0]["refused"].startswith("their consent covers workspaces you do not manage")
    assert "memory" not in LearningConsent.objects.get(user=w["alice"], revoked_at=None).classes


# ---- what fixed it, and who started it --------------------------------------------------------------------------

PROOF = {"how": "prevents", "checked": "Sent the same relay again on the live site: it arrived once, as it should."}


def test_an_agent_says_how_a_fix_works_and_what_it_tried_before_a_finding_is_done(w, monkeypatch):
    from apps.common import github_public  # noqa: PLC0415
    from apps.events import activity  # noqa: PLC0415

    path, token = f"/api/w/connect/brain/outputs/{w['finding'].pk}/status", _login(w)
    pr = "https://github.com/a/b/pull/2"
    changed = {"files": []}
    monkeypatch.setattr(github_public, "pull_request_files", lambda repo, number: changed["files"])

    def done(**body):
        r = Client().post(path, {"status": "done", "refs": [pr], **body}, content_type=J, **bearer_headers(token))
        return r.status_code, r.json()

    code, said = done()
    assert code == 422 and "`how`" in said["detail"] and "accepted" in said["detail"]
    code, said = done(how="prevents", checked="It merged.")
    assert code == 422 and "repeated" in said["detail"]
    assert done(how="advice", checked=PROOF["checked"])[0] == 422
    changed["files"] = [{"filename": "skills/review/SKILL.md", "additions": 9}, {"filename": "VERSION", "additions": 1}]
    code, said = done(**PROOF)
    assert code == 422 and "only documents" in said["detail"]                # a rule prevents nothing
    w["finding"].refresh_from_db()
    assert w["finding"].status != "done" and w["finding"].fix_proof == {}
    changed["files"].append({"filename": "hooks/links.py", "additions": 40})
    code, said = done(**PROOF)
    assert code == 200 and said["fix_proof"] == PROOF
    assert _facts(activity.BRAIN_FINDING_DONE)[-1]["how"] == "prevents"
    # Fixed another way later: the earlier fix's proof is not this one's, and a person need not give any.
    c = Client()
    c.force_login(w["connect_admin"])
    assert c.post(path, {"status": "open"}, content_type=J).status_code == 200
    assert c.post(path, {"status": "accepted", **PROOF}, content_type=J).status_code == 422
    assert c.post(path, {"status": "done"}, content_type=J).json()["fix_proof"] is None


@pytest.mark.parametrize(("files", "words"), [
    ([{"filename": "a/README.md", "additions": 3}], True),
    ([{"filename": "pyproject.toml", "additions": 1}], False),                          # a release alone says nothing
    ([{"filename": "a.md", "additions": 3}, {"filename": "pyproject.toml", "additions": 12}], False),
    ([{"filename": "a.md", "additions": 1}] * 100, False),                              # there may be more of them
    (None, False)])                                                                     # GitHub shows it to nobody
def test_a_fix_is_only_words_when_every_file_it_changed_can_be_seen_to_be(monkeypatch, files, words):
    from apps.brain import proof  # noqa: PLC0415
    from apps.common import github_public  # noqa: PLC0415

    def read(repo, number):
        if files is None:
            raise github_public.NotPublic("no")
        return files
    monkeypatch.setattr(github_public, "pull_request_files", read)
    pr = {"kind": "pr", "url": "https://github.com/a/b/pull/2"}
    assert proof.only_words([pr]) is words
    assert proof.only_words([pr, {"kind": "test", "url": "https://github.com/a/b/blob/HEAD/tests/t.py"}]) is False
    assert proof.only_words([]) is False


def _facts(kind):
    from apps.events.models import Activity  # noqa: PLC0415 — only these tests read the fact log

    return list(Activity.objects.filter(kind=kind).order_by("pk").values_list("meta", flat=True))


def test_a_finding_done_says_what_fixed_it_and_how_the_change_was_started(w):
    from apps.events import activity  # noqa: PLC0415

    path = f"/api/w/connect/brain/outputs/{w['finding'].pk}/status"
    asked = _login(w)                                                     # connect_admin asked cee in a chat
    assert Client().post(path, {"status": "done", "refs": ["not a link"]}, content_type=J,
                         **bearer_headers(asked)).status_code == 422
    assert Client().post(path, {"status": "accepted", "refs": ["https://github.com/a/b/pull/1"]}, content_type=J,
                         **bearer_headers(asked)).status_code == 422      # references go with done
    r = Client().post(path, {"status": "done", "refs": ["https://github.com/a/b/commit/abcdef1"], **PROOF}, content_type=J,
                      **bearer_headers(asked))
    assert r.status_code == 200, r.content
    assert r.json()["fix_refs"] == [{"kind": "commit", "url": "https://github.com/a/b/commit/abcdef1"}]
    [decided], [done] = _facts(activity.BRAIN_FINDING_DECIDED), _facts(activity.BRAIN_FINDING_DONE)
    assert decided["initiative"] == done["initiative"] == "asked" and done["refs"] == 1

    # A schedule's turn: nobody asked for this run, whoever set it up answers for it.
    findings_ = BrainOutput.objects.create(capability=w["system"], kind="finding", workspace=w["connect"],
                                           subject_type="system", subject="connect", title="another")
    scheduled = _login(w, kind="system", via="schedule", assurance="internal")
    r = Client().post(f"/api/w/connect/brain/outputs/{findings_.pk}/status",
                      {"status": "done", "refs": ["https://github.com/a/b/pull/2"], **PROOF}, content_type=J,
                      **bearer_headers(scheduled))
    assert r.status_code == 200, r.content
    assert [m["initiative"] for m in _facts(activity.BRAIN_FINDING_DONE)] == ["asked", "unprompted"]

    # A person marking it done may say nothing, and add what fixed it after.
    third = BrainOutput.objects.create(capability=w["system"], kind="finding", workspace=w["connect"],
                                       subject_type="system", subject="connect", title="third")
    c = Client()
    c.force_login(w["connect_admin"])
    refs = f"/api/w/connect/brain/outputs/{third.pk}/refs"
    assert c.post(refs, {"refs": ["https://github.com/a/b/pull/3"]}, content_type=J).status_code == 422  # not done
    r = c.post(f"/api/w/connect/brain/outputs/{third.pk}/status", {"status": "done"}, content_type=J)
    assert r.status_code == 200 and r.json()["fix_refs"] == []
    assert _facts(activity.BRAIN_FINDING_DONE)[-1]["initiative"] == "person"
    r = c.post(refs, {"refs": ["https://github.com/a/b/pull/3", "https://github.com/a/b/pull/3"]}, content_type=J)
    assert r.status_code == 200 and r.json()["fix_refs"] == [{"kind": "pr", "url": "https://github.com/a/b/pull/3"}]
    [evidenced] = _facts(activity.BRAIN_FINDING_EVIDENCED)
    assert evidenced == {**evidenced, "output": third.pk, "refs": 1, "initiative": "person"}
    assert c.post(refs, {"refs": ["https://github.com/a/b/pull/3"]}, content_type=J).status_code == 200
    assert len(_facts(activity.BRAIN_FINDING_EVIDENCED)) == 1               # nothing new, nothing recorded
    # ... and someone who may not set its status may not add to it either.
    other = Client()
    other.force_login(w["connect_editor"])
    assert other.post(refs, {"refs": ["https://github.com/a/b/pull/4"]}, content_type=J).status_code in (403, 404)


def test_a_task_key_is_a_reference_only_to_a_task_you_can_see(w):
    from apps.agents.models import AgentTask  # noqa: PLC0415

    task = AgentTask.objects.create(agent=w["cee"], ext_id="T1", title="fix it")
    task.refresh_from_db()
    assert task.key and task.workspace_id == "connect"
    c = Client()
    c.force_login(w["connect_admin"])
    path = f"/api/w/connect/brain/outputs/{w['finding'].pk}/status"
    r = c.post(path, {"status": "done", "refs": [task.key.lower()]}, content_type=J)
    assert r.status_code == 200, r.content
    assert r.json()["fix_refs"] == [{"kind": "task", "url": f"/w/connect/tasks/{task.key}"}]
    assert c.post(f"/api/w/connect/brain/outputs/{w['finding'].pk}/refs", {"refs": ["NOPE-999"]},
                  content_type=J).status_code == 422
