"""An agent sent to fix one record opens that record and marks it fixed, and that is all it gains.

acme: ada manages learning there and handles its failures; otto's login is an editor and does neither. ada, or a person
who may, dispatches otto naming ONE finding or investigation. Every test asks through the API, as otto's turn would."""
from __future__ import annotations

import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant, AgentProject
from apps.brain import fixes, sources
from apps.brain.models import BrainOutput, BrainRun, LearningGroup, LearningGroupMember, OutputLineage
from apps.canopy_sessions import carry_on, pr_watches
from apps.canopy_sessions.models import Message, PullRequestWatch, Session
from apps.common import github_public
from apps.events.models import Event
from apps.harness import act_as, caller_tokens, turn_agent_tokens
from apps.harness.models import ActAsGrant, FailureInvestigation, Runner, SentToFix, Turn
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in
from tests.fixtures.brain_world import brain_world, member, user
from tests.fixtures.built_once import built_once
from tests.fixtures.repair_agent import looks_into_failures
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db
J = "application/json"
PR = "https://example.org/fix/1"
PROOF = {"status": "done", "refs": [PR], "how": "prevents",
         "checked": "Closed the same card again on the live site and it did not come back."}
FIXED = {"note": "The cause is gone.", "still_broken": ""}
SECRET = "the words of a private chat"


def _agent(w, slug, role):
    login = user(f"{slug}-login")
    member(login, w["ws"], role)
    agent = Agent.objects.create(slug=slug, name=slug.title(), workspace=w["ws"], owner=w["owner"], user=login)
    AgentGrant.objects.create(agent=agent, kind=AgentGrant.WORKSPACE, subject_workspace=w["ws"], role="read_write")
    return agent


def _finding(w, title, **kw):
    return BrainOutput.objects.create(**{
        "capability": w["sys"], "kind": "finding", "workspace": w["ws"], "subject_type": "system", "subject": "acme",
        "title": title, **kw})


def _investigation(w, turn, name):
    return FailureInvestigation.objects.create(
        fingerprint=name, workspace=w["ws"], normalized_note=f"it said {SECRET}", sample_note=f'it said "{SECRET}"',
        first_seen=timezone.now(), last_seen=timezone.now(), turn_ids=[str(turn.pk)], found="told to its handler")


@built_once
def w():
    w = brain_world()
    w["ada"] = looks_into_failures(_agent(w, "ada", WorkspaceMembership.ADMIN))
    w["otto"] = _agent(w, "otto", WorkspaceMembership.EDITOR)
    w["sys"].operators.set([w["ada"]])
    w["box"] = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"],
                                     last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    Message.objects.create(session=w["session"], role=Message.USER, turn_index=0, plaintext=SECRET)
    open_ = Session.objects.create(workspace=w["ws"], agent=w["otto"], created_by=w["otto"].user,
                                   origin=Session.ORIGIN_WEB, title="otto's own")
    w["own_source"] = sources.for_session(open_)
    w["finding"] = _finding(w, "Settled cards resurface", judgment={"question": "Do it?", "basis": SECRET}, body={
        "what_happened": "Cards keep coming back.", "elsewhere": SECRET, "evidence": [
            {"source": w["source"].pk, "index": 0, "quote": SECRET},
            {"source": w["own_source"].pk, "index": 0, "quote": "otto saw it"}]})
    for src in (w["source"], w["own_source"]):
        OutputLineage.objects.create(output_kind="brain.output", output_id=str(w["finding"].pk), source=src, cited=True)
    w["other"] = _finding(w, "Something else")
    failed = asked_turn(w["alice"], chat_session=w["session"], status=Turn.FAILED)
    w["inv"], w["other_inv"] = _investigation(w, failed, "f1"), _investigation(w, failed, "f2")
    return w


def _login(w, turn) -> Client:
    return bearer_client(turn_agent_tokens.issue(turn, w["box"])["token"])


def _running(turn, w):
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now())
    turn.refresh_from_db()
    return turn


def _asked(w, slug, by, **kw):
    return asked_turn(by, agent=w[slug], prompt="x", status=Turn.RUNNING, claimed_by=w["box"], **kw)


def _dispatch(client, kind, record, agent="otto", ownership="managed"):
    return client.post("/api/harness/turns/", {
        "agent_slug": agent, "origin": "api", "idempotency_key": uuid.uuid4().hex, "prompt": "fix it",
        "ownership": ownership, "fixes": {"kind": kind, "id": record.pk}}, content_type=J)


def _sent(w, kind, record, client=None) -> Turn:
    """otto's turn, sent by ada (or `client`) to fix `record`, and running."""
    client = client or _login(w, _asked(w, "ada", w["owner"]))
    r = _dispatch(client, kind, record, ownership=None if client.session.get("_auth_user_id") else "managed")
    assert r.status_code == 201, r.content
    return _running(Turn.objects.get(pk=r.json()["id"]), w)


def _get(client, finding):
    return client.get(f"/api/brain/outputs/{finding.pk}")


def _set(client, finding, **body):
    return client.post(f"/api/brain/outputs/{finding.pk}/status", body or PROOF, content_type=J)


def _open(client, inv):
    return client.get(f"/api/harness/failure-investigations/{inv.pk}")


def _resolve(client, inv, **said):
    return client.post(f"/api/harness/failure-investigations/{inv.pk}/resolve", {**FIXED, **said}, content_type=J)


def _nothing(w, client):
    """`client` neither opens nor closes the finding or the investigation."""
    for r in (_get(client, w["finding"]), _set(client, w["finding"]), _open(client, w["inv"]), _resolve(client, w["inv"])):
        assert r.status_code in (401, 403, 404), (r.status_code, r.content[:300])
    w["finding"].refresh_from_db(), w["inv"].refresh_from_db()
    assert w["finding"].status == "open" and w["inv"].status == FailureInvestigation.OPEN


# ---- what it gains --------------------------------------------------------------------------------------------

def test_it_opens_its_finding_and_marks_it_done_with_the_usual_proof(w):
    otto = _login(w, _sent(w, "finding", w["finding"]))
    r = _get(otto, w["finding"])
    assert r.status_code == 200 and r.json()["sent_to_fix"] is True, r.content
    for short in ({"status": "done"}, {**PROOF, "refs": []}, {**PROOF, "how": None}, {**PROOF, "checked": "merged"}):
        assert _set(otto, w["finding"], **short).status_code == 422, short
    r = _set(otto, w["finding"])
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    w["finding"].refresh_from_db()
    assert w["finding"].status_by == w["otto"].user and w["finding"].fix_refs[0]["url"] == PR
    said = Event.objects.filter(source="brain.output", kind="output.status").latest("pk").payload
    assert said["agent"] == "otto" and said["sent_to_fix"] is True and said["for"] == w["owner"].email


def test_it_reads_only_the_quotes_from_sessions_it_may_read(w):
    otto = _login(w, _sent(w, "finding", w["finding"]))
    for r in (_get(otto, w["finding"]), _set(otto, w["finding"])):
        assert r.status_code == 200 and SECRET not in r.content.decode(), r.content
        body = r.json()["body"]
        assert [e["quote"] for e in body["evidence"]] == ["otto saw it"] and body["evidence_withheld"] == 1
        assert body["what_happened"] == "Cards keep coming back."


def test_it_opens_its_investigation_and_resolves_it_without_the_notes(w):
    otto = _login(w, _sent(w, "investigation", w["inv"]))
    r = _open(otto, w["inv"])
    assert r.status_code == 200 and len(r.json()["failed_turns"]) == 1, r.content
    assert _resolve(otto, w["inv"], still_broken=None).status_code == 409        # the same rules as any agent
    assert _resolve(otto, w["inv"], pr="https://github.com/x/y/pull/1", merged=False).status_code == 409
    done = _resolve(otto, w["inv"])
    assert done.status_code == 200, done.content
    for said in (r, done):
        assert SECRET not in said.content.decode() and said.json()["found"] == ""
    w["inv"].refresh_from_db()
    assert w["inv"].status == FailureInvestigation.RESOLVED and w["inv"].resolved_by == w["otto"].user
    assert SECRET in w["inv"].sample_note and _resolve(otto, w["inv"]).status_code == 409


def test_the_runners_own_closing_line_stays(w):
    FailureInvestigation.objects.filter(pk=w["inv"].pk).update(normalized_note="turn ended: refusal (adapter)")
    r = _open(_login(w, _sent(w, "investigation", w["inv"])), w["inv"])
    assert r.json()["normalized_note"] == "turn ended: refusal (adapter)" and SECRET not in r.content.decode()


def test_what_a_person_was_asked_is_not_shown(w):
    FailureInvestigation.objects.filter(pk=w["inv"].pk).update(status=FailureInvestigation.ESCALATED, ask=SECRET)
    otto = _login(w, _sent(w, "investigation", w["inv"]))
    for r in (_open(otto, w["inv"]), _resolve(otto, w["inv"])):
        assert r.status_code == 200 and SECRET not in r.content.decode(), r.content
    w["inv"].refresh_from_db()
    assert w["inv"].resolution_note == f"{FIXED['note']} It needed: {SECRET}"      # kept for those who handle it


def test_a_person_who_may_manage_it_sends_too(w):
    otto = _login(w, _sent(w, "finding", w["finding"], logged_in(w["owner"])))
    assert _set(otto, w["finding"]).status_code == 200


def test_a_scheduled_senders_person_answers_for_the_turn_it_dispatches(w):
    """Nobody asked for otto's turn, so the link carries the person who set the sender's schedule up."""
    clock = _asked(w, "ada", w["owner"], initiator_kind="system", initiator_via="cron", initiator_assurance="internal")
    turn = _sent(w, "finding", w["finding"], _login(w, clock))
    assert SentToFix.objects.get(turn=turn).answers_for == w["owner"]
    assert _set(_login(w, turn), w["finding"]).status_code == 200


def test_asked_by_a_person_to_fix_it_the_agent_closes_it_in_that_conversation(w):
    session, turn = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None)
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="user", initiator_user=w["owner"],
                                           initiator_assurance="session")
    assert "set_output_status" in turn.prompt
    otto = _login(w, _running(turn, w))
    assert _get(otto, w["finding"]).status_code == 200 and _get(otto, w["other"]).status_code in (403, 404)
    assert _set(otto, w["finding"]).status_code == 200
    # Someone else writing in it later does not carry the sender's right.
    BrainOutput.objects.filter(pk=w["finding"].pk).update(status="accepted")
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    later = asked_turn(w["alice"], chat_session=session, status=Turn.RUNNING, claimed_by=w["box"])
    assert _set(_login(w, later), w["finding"]).status_code == 404


def test_asked_only_to_check_it_gains_nothing(w):
    _session, turn = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None, purpose=fixes.CHECK)
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="user", initiator_user=w["owner"],
                                           initiator_assurance="session")
    assert "set_output_status" not in turn.prompt
    _nothing(w, _login(w, _running(turn, w)))


def _by_owner(turn, w, **kw):
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="user", initiator_user=w["owner"],
                                           initiator_assurance="session", **kw)
    return _login(w, _running(turn, w))


@pytest.mark.parametrize("then", [fixes.CHECK, fixes.TALK])
def test_asked_only_to_check_or_talk_later_in_that_conversation_ends_it(w, then):
    session, first = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None)
    assert _get(_by_owner(first, w), w["finding"]).status_code == 200
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    again, turn = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None, purpose=then)
    assert again.pk == session.pk
    otto = _by_owner(turn, w)
    assert _get(otto, w["finding"]).status_code in (403, 404) and _set(otto, w["finding"]).status_code == 404
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _again, fix = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None)
    assert _set(_by_owner(fix, w), w["finding"]).status_code == 200


def test_a_person_acting_as_a_viewer_does_not_carry_their_right(w):
    _session, turn = fixes.start(w["finding"], user=w["owner"], slug="otto", initiator=None)
    otto = _by_owner(turn, w, origin_ref={**(turn.origin_ref or {}), "acts_as": "viewer"})
    assert _get(otto, w["finding"]).status_code in (403, 404) and _set(otto, w["finding"]).status_code == 404


@pytest.mark.parametrize("closed", ["personal", "its people only", "group"])
def test_a_projects_finding_goes_only_to_an_agent_that_reads_its_learning(w, closed):
    """The owner leads the project; otto is a member of the workspace and not on the project."""
    kw = {"visibility": AgentProject.PERSONAL} if closed == "personal" else {"learning_people_only": True}
    project = AgentProject.objects.create(agent=None, workspace=w["ws"], owner_user=w["owner"], name="Plan", **kw)
    subject = {"subject_type": "project", "subject": str(project.pk)}
    if closed == "group":
        group = LearningGroup.objects.create(workspace=w["ws"], handle="g", name="G", created_by=w["owner"])
        LearningGroupMember.objects.create(group=group, project=project)
        subject = {"subject_type": "group", "subject": str(group.pk)}
    f = _finding(w, "about the plan", capability=w["proj"], **subject)
    owner = logged_in(w["owner"])
    r = _dispatch(owner, "finding", f, ownership=None)
    assert r.status_code == 422 and "does not read what finding" in r.json()["detail"], r.content
    project.member_agents.add(w["otto"])
    turn = _sent(w, "finding", f, owner)
    assert _get(_login(w, turn), f).status_code == 200
    project.member_agents.remove(w["otto"])
    assert _get(_login(w, turn), f).status_code in (403, 404) and _set(_login(w, turn), f).status_code == 404


# ---- what stays refused ---------------------------------------------------------------------------------------

def test_no_other_record_no_list_and_no_other_change(w):
    otto = _login(w, _sent(w, "finding", w["finding"]))
    f = w["finding"].pk
    for status in ("open", "accepted", "dismissed"):
        assert _set(otto, w["finding"], status=status).status_code == 403
    for tail, body in (("restate", {"judgment": {"confidence": 0.1, "basis": "a guess", "stakes": "low", "route": "act"}}),
                       ("refs", {"refs": [PR]}), ("merge", {"duplicate": w["other"].pk}),
                       ("uncount", {"session_id": str(w["session"].pk), "why": "no"}), ("fix", {})):
        r = otto.post(f"/api/brain/outputs/{f}/{tail}", body, content_type=J)
        assert r.status_code in (403, 404), (tail, r.status_code, r.content[:200])
    assert otto.get("/api/brain/outputs/").status_code == 403
    assert _get(otto, w["other"]).status_code == 403 and _set(otto, w["other"]).status_code == 404
    assert _open(otto, w["inv"]).status_code == 404 and _resolve(otto, w["inv"]).status_code == 404
    BrainOutput.objects.filter(pk=f).update(status="dismissed")                 # the people's decision stands
    assert _set(otto, w["finding"]).status_code == 403


def test_an_investigations_fixer_touches_no_other_and_hands_nothing_off(w):
    otto = _login(w, _sent(w, "investigation", w["inv"]))
    assert _open(otto, w["other_inv"]).status_code == 404
    assert _resolve(otto, w["inv"], also=[w["other_inv"].pk]).status_code == 404
    assert otto.get("/api/harness/failure-investigations/").json()["items"] == []
    r = otto.post(f"/api/harness/failure-investigations/{w['inv'].pk}/hand-off", {"ask": "Look."}, content_type=J)
    assert r.status_code == 404
    w["inv"].refresh_from_db()
    assert w["inv"].status == FailureInvestigation.OPEN


def test_the_agents_word_is_not_a_link(w):
    """A prompt, an `origin_ref`, a header or a close-out naming the record opens nothing."""
    ref = {"sent_to_fix": {"kind": "finding", "id": w["finding"].pk}, "auto_debug": w["inv"].pk}
    real = _sent(w, "finding", w["finding"])
    Turn.objects.filter(pk=real.pk).update(status=Turn.DONE)
    turn = _asked(w, "otto", w["owner"], origin_ref=ref)
    token = turn_agent_tokens.issue(turn, w["box"])["token"]
    _nothing(w, bearer_client(token))
    _nothing(w, bearer_client(token, HTTP_X_CANOPY_TURN_ID=str(real.pk)))
    session, _turn = fixes.start(w["other"], user=w["owner"], slug="otto", initiator=None)
    named = _asked(w, "otto", w["owner"], origin_ref={"chat_session_id": str(session.pk)})
    assert _set(_login(w, named), w["other"]).status_code == 404


@pytest.mark.parametrize("kind, record", [("finding", "finding"), ("investigation", "inv")])
def test_only_someone_who_may_manage_the_record_sends(w, kind, record):
    """otto itself, a member, ada working for a member (a finding), a stored token and an OAuth client."""
    senders = {"otto": _login(w, _asked(w, "otto", w["owner"])), "a member": logged_in(w["alice"]),
               "stored": pat_client(w["ada"].user)}
    if kind == "finding":
        senders["ada for a member"] = _login(w, _asked(w, "ada", w["alice"]))
        senders["ada for nobody"] = _login(w, _asked(w, "ada", None, initiator_kind="agent",
                                                     initiator_assurance="internal"))
    for name, client in senders.items():
        r = _dispatch(client, kind, w[record])
        assert r.status_code in (403, 404), (name, r.status_code, r.content[:200])
    assert not SentToFix.objects.exists()


def test_a_dispatch_the_agent_could_not_use_is_refused_with_why(w):
    away = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["owner"])
    member(w["owner"], away, WorkspaceMembership.OWNER)
    login = user("stranger-login")
    member(login, away)
    member(login, w["ws"])                                    # a member here, but another organisation's agent
    Agent.objects.create(slug="stranger", name="Stranger", workspace=away, owner=w["owner"], user=login)
    Agent.objects.create(slug="loginless", name="Loginless", workspace=w["ws"], owner=w["owner"])
    for slug in ("stranger", "loginless"):
        r = _dispatch(logged_in(w["owner"]), "finding", w["finding"], agent=slug)
        assert r.status_code == 422 and f"{slug} is not a member" in r.json()["detail"], r.content
    about_alice = _finding(w, "hers", capability=w["coach"], subject_type="person", subject=str(w["alice"].pk))
    assert _dispatch(logged_in(w["alice"]), "finding", about_alice).status_code == 403


def test_it_ends_with_the_turn_and_a_later_turn_has_nothing(w):
    turn = _sent(w, "finding", w["finding"])
    token = turn_agent_tokens.issue(turn, w["box"])["token"]
    assert _get(bearer_client(token), w["finding"]).status_code == 200
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _nothing(w, bearer_client(token))
    _nothing(w, _login(w, _asked(w, "otto", w["owner"])))


@pytest.mark.parametrize("kind, record", [("finding", "finding"), ("investigation", "inv")])
def test_it_ends_when_the_sender_may_no_longer_manage_the_record(w, kind, record):
    otto = _login(w, _sent(w, kind, w[record]))
    look = _get if kind == "finding" else _open
    assert look(otto, w[record]).status_code == 200
    WorkspaceMembership.objects.filter(user=w["ada"].user).update(role=WorkspaceMembership.VIEWER)
    if kind == "investigation":                               # its debugger is another agent now
        looks_into_failures(_agent(w, "eve", WorkspaceMembership.EDITOR))
    _nothing(w, otto)


@pytest.mark.parametrize("kind, record", [("finding", "finding"), ("investigation", "inv")])
def test_no_other_credential_carries_it(w, kind, record):
    turn = _sent(w, kind, w[record])
    # The caller token of the same turn, asked by someone with no say here.
    Turn.objects.filter(pk=turn.pk).update(initiator_user=w["alice"], initiator_kind="user", initiator_via="chat",
                                           initiator_assurance="session", origin_ref={})
    turn.refresh_from_db()
    _nothing(w, bearer_client(caller_tokens.mint(turn)))
    _nothing(w, pat_client(w["otto"].user))
    grant = ActAsGrant.objects.create(
        person=w["alice"], agent=w["otto"], turn=turn, login_token_id=1, reason="x", requested_scope="write",
        scope="write", status=ActAsGrant.APPROVED, request_expires_at=timezone.now() + timezone.timedelta(minutes=30),
        approved_at=timezone.now(), expires_at=timezone.now() + timezone.timedelta(minutes=30))
    _nothing(w, bearer_client(act_as.collect_token(grant)))
    from apps.oauth_server.models import OAuthClient, OAuthGrant

    app = OAuthClient.objects.create(client_id="c", client_name="Claude", redirect_uris=[])
    raw, _ = PersonalToken.create_for_user(user=w["otto"].user, label="oauth", ttl=timezone.timedelta(hours=1),
                                           oauth_grant=OAuthGrant.objects.create(client=app, user=w["otto"].user))
    _nothing(w, bearer_client(raw))


@pytest.mark.parametrize("kind, record", [("finding", "finding"), ("investigation", "inv")])
@pytest.mark.parametrize("what", ["confined", "sensitive", "contact", "learning run"])
def test_never_in_a_confined_sensitive_contact_or_learning_turn(w, kind, record, what):
    turn = _sent(w, kind, w[record])
    token = turn_agent_tokens.issue(turn, w["box"])["token"]
    assert (_get if kind == "finding" else _open)(bearer_client(token), w[record]).status_code == 200
    changed = {"confined": {"capability": "read"}, "contact": {"initiator_kind": "contact", "initiator_user": None},
               "learning run": {"initiator_kind": "system", "initiator_via": "brain-run"}}.get(what)
    if changed:
        Turn.objects.filter(pk=turn.pk).update(**changed)
    else:
        private = Session.objects.create(workspace=w["ws"], agent=w["otto"],
                                         metadata={"runner_requirements": ["sensitive_data"]})
        Turn.objects.filter(pk=turn.pk).update(agent=None, chat_session=private)
    _nothing(w, bearer_client(token))


def test_a_learning_run_sends_nobody(w):
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="improve",
                                  state=BrainRun.OPEN, scope="acme")
    conv = Session.objects.create(workspace=w["ws"], agent=w["ada"], metadata={"brain_run": run.pk})
    turn = asked_turn(w["owner"], chat_session=conv, status=Turn.RUNNING, claimed_by=w["box"], initiator_kind="system",
                      initiator_via="brain-run", initiator_assurance="internal")
    for kind, record in (("finding", w["finding"]), ("investigation", w["inv"])):
        assert _dispatch(_login(w, turn), kind, record).status_code in (403, 404)
    assert not SentToFix.objects.exists()


# ---- the later turns canopy itself starts to go on with it ------------------------------------------------------

@pytest.fixture
def pull(monkeypatch):
    """Pull request 7 of a public repository, open: the wait ends when its time is up."""
    page = {"state": "open", "merged": False, "mergeable_state": "blocked", "base": {"ref": "main"}}
    monkeypatch.setattr(github_public, "pull_request", lambda repo, number: page)
    monkeypatch.setattr(github_public, "get", lambda *a, **kw: [])
    return page


def _unasked(w):
    """ada, in a turn the clock started: no person asked for what it dispatches."""
    return _login(w, _asked(w, "ada", w["owner"], initiator_kind="system", initiator_via="cron",
                            initiator_assurance="internal"))


def _in_conversation(w, turn) -> Session:
    """The conversation a runner made for `turn`."""
    session = Session.objects.create(workspace=w["ws"], agent=w["otto"], origin=Session.ORIGIN_WEB)
    Turn.objects.filter(pk=turn.pk).update(canopy_session=session)
    return session


def _waits(client, status=200):
    r = client.post("/api/canopy-sessions/pull-request-watches", {"repo": "acme/site", "number": 7}, content_type=J)
    assert r.status_code == status, r.content


def _woken(w, session) -> Turn:
    """The turn canopy starts when the wait is over."""
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
    pr_watches.tick(now=timezone.now() + timezone.timedelta(hours=7))
    return _running(PullRequestWatch.objects.latest("pk").woke, w)


@pytest.mark.parametrize("asked", [False, True])
def test_after_its_wait_it_still_marks_it_done(w, pull, asked):
    first = _sent(w, "finding", w["finding"], None if asked else _unasked(w))
    session = _in_conversation(w, first)
    _waits(_login(w, first))
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    second = _woken(w, session)
    _waits(_login(w, second))                                   # and once more, for the deploy
    third = _woken(w, session)
    assert third.pk != second.pk and third.initiator_kind == "system"
    otto = _login(w, third)
    assert _get(otto, w["other"]).status_code == 403 and _set(otto, w["other"]).status_code in (403, 404)
    for refused in ({"status": "open", "why": "x"}, {"status": "dismissed"}):
        assert _set(otto, w["finding"], **refused).status_code == 403
    assert _set(otto, w["finding"], status="done").status_code == 422
    assert _set(otto, w["finding"]).status_code == 200


def _from(w, asker, **sent) -> Turn:
    """otto's turn on the investigation, sent by ada from a turn of this asker. `fixes` None: the same, naming nothing."""
    kw = {"unverified": {"initiator_assurance": "unverified"},
          "nobody": {"initiator_kind": "system", "initiator_user": None, "initiator_assurance": "internal"},
          "the clock": {"initiator_kind": "system", "initiator_via": "cron", "initiator_assurance": "internal"}}[asker]
    r = _login(w, _asked(w, "ada", w["owner"], **kw)).post("/api/harness/turns/", {
        "agent_slug": "otto", "origin": "api", "idempotency_key": uuid.uuid4().hex, "prompt": "fix it",
        "ownership": "managed", "fixes": {"kind": "investigation", "id": w["inv"].pk}, **sent}, content_type=J)
    assert r.status_code == 201, r.content
    return _running(Turn.objects.get(pk=r.json()["id"]), w)


@pytest.mark.parametrize("asker,status", [("unverified", 403), ("nobody", 200), ("the clock", 200)])
def test_it_waits_as_itself_only_when_someone_answers_or_nobody_asked(w, pull, asker, status):
    turn = _from(w, asker)
    _in_conversation(w, turn)
    _waits(_login(w, turn), status)
    assert PullRequestWatch.objects.exists() is (status == 200)


@pytest.mark.parametrize("said", [{}, {"fixes": None}, {"origin_ref": {"unattended_dispatch": True}},
                                  {"origin_ref": "a turn nobody asked for"}])
def test_a_sender_canopy_cannot_vouch_for_gains_nothing_by_what_it_says(w, pull, said):
    if isinstance(said.get("origin_ref"), str):
        said = {"origin_ref": {"continues_turn": str(_from(w, "nobody").pk)}}
    turn = _from(w, "unverified", **said)
    _in_conversation(w, turn)
    _waits(_login(w, turn), 403)


def test_cut_off_and_carried_on_a_turn_nobody_asked_for_still_waits(w, pull):
    first = _from(w, "nobody")
    session = _in_conversation(w, first)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    _waits(_login(w, _running(carry_on.after_cut_off(session, first, ref={}), w)))


def test_after_its_wait_it_resolves_its_investigation(w, pull):
    first = _sent(w, "investigation", w["inv"], _unasked(w))
    session = _in_conversation(w, first)
    _waits(_login(w, first))
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    assert _resolve(_login(w, _woken(w, session)), w["inv"]).status_code == 200


@pytest.mark.parametrize("cut", ["moved", "a fault"])
def test_cut_off_and_carried_on_it_still_marks_it_done(w, cut):
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    on = (carry_on.where_it_is(session, source="cloud-1", turn=first, question=None, key="k") if cut == "moved"
          else carry_on.after_cut_off(session, first, ref={}))
    assert _set(_login(w, _running(on, w)), w["finding"]).status_code == 200


def test_it_ends_after_the_wait_too_when_the_sender_lost_the_right(w, pull):
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    _waits(_login(w, first))
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    otto = _login(w, _woken(w, session))
    assert _get(otto, w["finding"]).status_code == 200
    WorkspaceMembership.objects.filter(user=w["ada"].user).update(role=WorkspaceMembership.VIEWER)
    _nothing(w, otto)


def test_only_waits_of_one_errand_come_as_one_message(w, pull):
    """The turn that reads the message is sent to the record: no wait that had nothing to do with it joins."""
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    plain = asked_turn(w["alice"], chat_session=session, status=Turn.DONE, claimed_by=w["box"])
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    for number, turn in ((7, first), (8, first), (9, plain)):
        PullRequestWatch.objects.create(session=session, turn=turn, accountable=w["otto"].user, repo="acme/site",
                                        number=number, expires_at=timezone.now())
    pr_watches.tick()
    told = Turn.objects.get(initiator_via="pr_watch")
    assert "pull/7" in told.prompt and "pull/8" in told.prompt and "pull/9" not in told.prompt
    assert _set(_login(w, _running(told, w)), w["finding"]).status_code == 200
    Turn.objects.filter(pk=told.pk).update(status=Turn.DONE)
    pr_watches.tick()
    other = Turn.objects.exclude(pk=told.pk).get(initiator_via="pr_watch")
    assert "pull/9" in other.prompt and not SentToFix.objects.filter(turn=other).exists()


@pytest.mark.parametrize("by", ["a person", "another agent", "canopy's news"])
def test_a_message_in_the_same_conversation_carries_nothing(w, pull, by):
    """Not the turn it starts, nor the one canopy starts when THAT turn's wait is over."""
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    who = {"a person": {}, "another agent": {"initiator_user": w["ada"].user},
           "canopy's news": {"initiator_kind": "system", "initiator_via": "child_idle"}}[by]
    said = {"continues_turn": str(first.pk)}                    # the sender's own word: nothing
    turn = asked_turn(w["alice"], chat_session=session, status=Turn.RUNNING, claimed_by=w["box"], origin_ref=said, **who)
    _nothing(w, _login(w, turn))
    PullRequestWatch.objects.create(session=session, turn=turn, accountable=w["otto"].user, repo="acme/site", number=7,
                                    expires_at=timezone.now())
    _nothing(w, _login(w, _woken(w, session)))


def test_a_conversation_another_agent_took_over_carries_nothing(w):
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    eve = _agent(w, "eve", WorkspaceMembership.EDITOR)
    Session.objects.filter(pk=session.pk).update(agent=eve)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    on = carry_on.after_cut_off(Session.objects.get(pk=session.pk), first, ref={})
    assert not SentToFix.objects.filter(turn=on).exists()


@pytest.mark.parametrize("what", ["confined", "sensitive", "learning run"])
def test_the_later_turn_is_refused_where_the_first_would_be(w, what):
    first = _sent(w, "finding", w["finding"], _unasked(w))
    session = _in_conversation(w, first)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    on = _running(carry_on.after_cut_off(session, first, ref={}), w)
    otto = _login(w, on)
    assert _get(otto, w["finding"]).status_code == 200
    if what == "confined":
        Turn.objects.filter(pk=on.pk).update(capability="read")
    else:
        Session.objects.filter(pk=session.pk).update(metadata=(
            {"brain_run": 1} if what == "learning run" else {"runner_requirements": ["sensitive_data"]}))
    _nothing(w, otto)
