"""An approved AWS grant belongs to the ONE canopy conversation that asked for it (`apps/agents/aws_askers.py`).

Pinned, at the routes and with the logins canopy-web itself issues: two conversations of one agent asking for
one role each file their own request; a grant approved for one answers only that one, custodial and sealed; a
later turn of the same conversation keeps it; the conversation comes from the caller's credential, never from
what the caller sends; a person at a CLI holds a grant for their own token calls only; an agent's stored login
proves no conversation, so it is given nothing to hold; and the approver reads which conversation asked, with a
link, and who started it.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents import api_aws, aws_sealed, roles
from apps.agents.models import Agent, AgentAwsRoleRequest
from apps.approvals import asker
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions import send as session_send
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events.models import SettingChange
from apps.harness import initiator, turn_agent_tokens
from apps.harness.models import Runner, Turn, TurnAgentToken
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.access_helpers import allow
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import approve_approval
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db

J = "application/json"
READ_ARN = "arn:aws:iam::858923557655:role/labs-jj-observe-readonly"
RW_ARN = "arn:aws:iam::858923557655:role/labs-jj-agent-readwrite"


class FakeSts:
    def __init__(self):
        self.calls: list[dict] = []

    def assume_role(self, **kw):
        self.calls.append(kw)
        return {"Credentials": {
            "AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "secret", "SessionToken": "tok",
            "Expiration": timezone.now() + dt.timedelta(seconds=kw["DurationSeconds"])}}


@pytest.fixture()
def sts(monkeypatch, settings):
    settings.CANOPY_AWS_ROLES = {"labs-read": READ_ARN, "labs-readwrite": RW_ARN}
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-read": ["hal"], "labs-readwrite": []}
    settings.CANOPY_AWS_SEALED_ONLY_ROLES = []
    fake = FakeSts()
    monkeypatch.setattr(api_aws, "sts_client", lambda: fake)
    return fake


class World:
    def __init__(self):
        ws = self.ws = a_workspace("dimagi")
        self.owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)
        self.editor = a_member(ws, email="ed@dimagi.com", role=M.EDITOR)
        self.other_editor = a_member(ws, email="bo@dimagi.com", role=M.EDITOR)
        self.viewer = a_member(ws, email="vi@dimagi.com", role=M.VIEWER)
        self.ace_login = a_member(ws, email="ace@dimagi-ai.com", role=M.VIEWER)
        self.ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=self.owner, user=self.ace_login)
        self.box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=self.owner, workspace=ws)

    def chat(self, title="Resize the database", **kw):
        return Session.objects.create(agent=self.ace, workspace=self.ws, title=title, **kw)

    def turn(self, *, chat=None, by=None, status=Turn.RUNNING, **kw):
        who = (dict(initiator_kind="user", initiator_via="chat", initiator_assurance="session", initiator_user=by)
               if by is not None else dict(initiator_kind="system", initiator_via="schedule"))
        origin = Turn.ORIGIN_CANOPY_WEB_CHAT if chat is not None else Turn.ORIGIN_CANOPY_SCHEDULER
        target = {"chat_session": chat} if chat is not None else {"agent": self.ace}
        return Turn.objects.create(**target, prompt="x", idempotency_key=uuid.uuid4().hex, status=status,
                                   claimed_by=self.box, **({"origin": origin} | who | kw))

    def login(self, turn, *, session=None):
        """The login canopy-web issues for `turn` (`turn_agent_tokens`), or for its laptop `session`."""
        raw, token = PersonalToken.create_for_user(user=self.ace_login, label="turn")
        TurnAgentToken.objects.create(turn=turn, token=token, runner=self.box, session=session)
        return bearer_client(raw)

    def talk(self, by=None, title="Resize the database"):
        """A running chat turn in a conversation of its own, as its agent login."""
        return self.login(self.turn(chat=self.chat(title), by=by or self.owner))


@built_once
def w():
    return World()


def _ask(c, reason="resize the labs RDS", **kw):
    body = {"role": "labs-readwrite", "reason": reason} | kw
    return c.post("/api/agents/ace/aws-role-requests", json.dumps(body), content_type=J)


def _creds(c, sealed=False, role="labs-readwrite", **headers):
    return c.post("/api/agents/ace/aws-credentials" + ("/sealed" if sealed else ""), json.dumps({"role": role}),
                  content_type=J, **headers)


def _granted(w, c, **kw):
    r = _ask(c, **kw)
    assert r.status_code == 201, r.content
    done = approve_approval(w.owner, r.json()["approval_id"])
    assert done.status_code == 200 and done.json()["status"] == "done", done.content
    return r.json()


def _seal(grant_id, settings):
    """Make a custodial grant a sealed one holding a live session (ciphertext nobody opens here)."""
    settings.CANOPY_AWS_SEALED_ONLY_ROLES = ["labs-readwrite"]
    AgentAwsRoleRequest.objects.filter(pk=grant_id).update(
        delivery="sealed", sealed_session="zks1:x", sealed_session_expires_at=timezone.now() + dt.timedelta(minutes=50))


# --- one grant, one conversation ------------------------------------------------------------------


def test_two_conversations_asking_for_one_role_file_two_requests(w, sts):
    a, b = w.talk(), w.talk(title="Restore a backup")
    first, second = _ask(a, "resize the labs RDS"), _ask(b, "restore a rehearsal copy")
    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json()["id"] != second.json()["id"]
    assert second.json()["reason"] == "restore a rehearsal copy"
    again = _ask(a, "still resizing")
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]


@pytest.mark.parametrize("sealed", [False, True])
def test_a_grant_answers_only_the_conversation_that_asked(w, sts, settings, sealed):
    a, b = w.talk(), w.talk(title="Restore a backup")
    card = _granted(w, a)
    if sealed:
        _seal(card["id"], settings)
    assert _creds(a, sealed).status_code == 200
    refused = _creds(b, sealed)
    assert refused.status_code == 403, refused.content
    assert refused.json()["error"] == "approval_required"
    assert refused.json()["request_with"] == "POST /api/agents/ace/aws-role-requests"


def test_a_later_turn_of_the_same_conversation_keeps_the_grant(w, sts):
    chat = w.chat()
    first = w.turn(chat=chat, by=w.owner)
    _granted(w, w.login(first))
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    assert _creds(w.login(w.turn(chat=chat, by=w.owner))).status_code == 200


def test_a_laptop_conversation_keeps_the_grant_between_its_turns(w, sts):
    chat = w.chat()
    RunnerBinding.objects.create(session=chat, runner=w.box, session_key="k1")
    turn = w.turn(by=w.owner, status=Turn.DONE, session_key="k1")
    laptop = w.login(turn, session=chat)
    _granted(w, laptop)
    assert _creds(laptop).status_code == 200
    assert _creds(w.talk(title="another")).status_code == 403


def test_a_turn_that_asks_before_its_conversation_exists_keeps_the_grant_in_it(w, sts):
    """A cloud agent turn asks for its login before its runner records the session it opened."""
    turn = w.turn()
    mine = w.login(turn)
    _granted(w, mine)
    assert _creds(mine).status_code == 200
    chat = w.chat("Weekly check")
    Turn.objects.filter(pk=turn.pk).update(canopy_session=chat)
    assert _creds(mine).status_code == 200
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert _creds(w.login(w.turn(chat=chat, by=w.owner))).status_code == 200
    assert _creds(w.login(w.turn())).status_code == 403          # the next scheduled run is another conversation


def test_the_conversation_is_never_what_the_caller_says(w, sts):
    chat = w.chat()
    turn = w.turn(chat=chat, by=w.owner)
    _granted(w, w.login(turn))
    other = w.talk(title="another")
    claimed = {"HTTP_X_CANOPY_PARENT_SESSION": str(chat.pk), "HTTP_X_CANOPY_PARENT_TURN": str(turn.pk),
               "HTTP_X_CANOPY_TURN_ID": str(turn.pk)}
    assert _creds(other, **claimed).status_code == 403
    assert _ask(other, session=str(chat.pk)).status_code == 422   # not a field


# --- no conversation ------------------------------------------------------------------------------


def test_a_person_at_a_cli_holds_a_grant_for_their_own_calls_only(w, sts):
    me = pat_client(w.editor)
    _granted(w, me)
    assert _creds(me).status_code == 200
    assert _creds(pat_client(w.other_editor)).status_code == 403
    assert _creds(w.talk(by=w.editor)).status_code == 403          # not the agent's conversations either


def test_an_agents_stored_login_proves_no_conversation(w, sts):
    _granted(w, w.talk())
    stored = pat_client(w.ace_login)
    assert _creds(stored).status_code == 403
    r = _ask(stored)
    assert r.status_code == 422 and "conversation" in r.json()["detail"]
    assert AgentAwsRoleRequest.objects.count() == 1


def test_a_grant_from_before_this_rule_answers_nobody_and_a_waiting_one_cannot_be_approved(w, sts):
    a = w.talk()
    card = _granted(w, a)
    AgentAwsRoleRequest.objects.update(asked_from="", session=None, turn=None)
    assert _creds(a).status_code == 403
    assert _creds(pat_client(w.ace_login)).status_code == 403
    waiting = _ask(a).json()
    assert waiting["id"] != card["id"]
    AgentAwsRoleRequest.objects.filter(pk=waiting["id"]).update(asked_from="", session=None, turn=None)
    assert approve_approval(w.owner, waiting["approval_id"]).status_code == 422


def test_a_standing_role_needs_no_conversation(w, sts, settings):
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-read": ["ace"], "labs-readwrite": []}
    r = _creds(pat_client(w.ace_login), role="labs-read")
    assert r.status_code == 200 and r.json()["grant"] is None
    a = w.talk()
    card = _granted(w, a)
    assert _creds(a).json()["grant"] == card["id"]                 # the CLI keeps no grant's keys


# --- handing a grant back -------------------------------------------------------------------------


def _end(c, grant_id, body=None):
    return c.delete(f"/api/agents/ace/aws-role-requests/{grant_id}",
                    **({"data": json.dumps(body), "content_type": J} if body else {}))


@pytest.mark.parametrize("sealed", [False, True])
def test_the_conversation_that_holds_a_grant_ends_it_early_and_the_record_says_so(w, sts, settings, sealed):
    a = w.talk()
    card = _granted(w, a)
    if sealed:
        _seal(card["id"], settings)
    before = AgentAwsRoleRequest.objects.get(pk=card["id"])
    r = _end(a, card["id"])
    assert r.status_code == 200, r.content
    assert r.json()["status"] == "revoked" and r.json()["revoked_by"] == "ace@dimagi-ai.com"
    after = AgentAwsRoleRequest.objects.get(pk=card["id"])
    assert after.revoked_by == w.ace_login and after.revoked_at is not None
    assert (after.expires_at, after.minutes, after.role, after.approved_by) == (
        before.expires_at, before.minutes, before.role, before.approved_by)
    assert after.sealed_session == before.sealed_session
    refused = _creds(a, sealed)
    assert refused.status_code == 403 and refused.json()["error"] == "approval_required"
    # Ended is ended: neither the holder nor its approver's old yes brings it back.
    assert _end(a, card["id"]).status_code == 409
    assert approve_approval(w.owner, card["approval_id"]).status_code != 200
    assert AgentAwsRoleRequest.objects.get(pk=card["id"]).status == "revoked"


def test_the_settings_audit_names_the_agent_that_ended_its_grant(w, sts):
    a = w.talk()
    card = _granted(w, a)
    assert _end(a, card["id"]).status_code == 200
    row = SettingChange.objects.get(actor=w.ace_login, method="DELETE")
    assert row.actor_email == "ace@dimagi-ai.com" and f"aws-role-requests/{card['id']}" in row.path


def test_a_later_turn_of_the_conversation_may_end_its_grant(w, sts):
    chat = w.chat()
    first = w.turn(chat=chat, by=w.owner)
    card = _granted(w, w.login(first))
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    assert _end(w.login(w.turn(chat=chat, by=w.owner)), card["id"]).json()["status"] == "revoked"


def test_nobody_else_ends_a_conversations_grant(w, sts):
    """Not another conversation of the agent, its stored login, or a member who works the agent; and a grant from
    before canopy recorded whose it is belongs to nobody."""
    a = w.talk()
    card = _granted(w, a)
    for other in (w.talk(title="Restore a backup"), pat_client(w.ace_login), pat_client(w.editor)):
        assert _end(other, card["id"]).status_code == 403
    assert _creds(a).status_code == 200
    AgentAwsRoleRequest.objects.filter(pk=card["id"]).update(asked_from="", session=None, turn=None)
    assert _end(a, card["id"]).status_code == 403
    assert _end(pat_client(w.owner), card["id"]).json()["status"] == "revoked"


def test_a_person_ends_the_grant_their_own_token_asked_for(w, sts):
    card = _granted(w, pat_client(w.editor))
    assert _end(pat_client(w.other_editor), card["id"]).status_code == 403
    r = _end(pat_client(w.editor), card["id"])
    assert r.status_code == 200 and r.json()["revoked_by"] == "ed@dimagi.com"


# --- whose turn reaches it ------------------------------------------------------------------------


def _sent(w, user):
    """`user` sends the agent a chat message through canopy's own send; the box claims and runs that turn and
    asks for the agent's login. (turn, the login client or None)"""
    chat = Session.objects.create(agent=w.ace, workspace=w.ws, title="a question", created_by=user)
    _msg, turn = session_send.send_message(session=chat, text="go", user=user, client_id=uuid.uuid4().hex,
                                           origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                           initiator=initiator.for_user(user, via=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                                                        assurance=initiator.SESSION))
    turn.refresh_from_db()
    if turn.status != Turn.QUEUED:
        return turn, None                                       # refused: no box ever runs it
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w.box)
    turn.refresh_from_db()
    try:
        return turn, bearer_client(turn_agent_tokens.issue(turn, w.box)["token"])
    except turn_agent_tokens.Refused:
        return turn, None


def test_a_read_only_persons_turn_has_no_agent_login_to_ask_with(w, sts):
    turn, login = _sent(w, w.viewer)
    assert turn.status == Turn.CANCELLED and login is None      # no line on the access list: refused
    allow(w.ace, role=roles.READ_ONLY)
    turn, login = _sent(w, w.viewer)
    assert turn.status == Turn.RUNNING and turn.capability and login is None
    assert _creds(pat_client(w.viewer), sealed=True).status_code == 403
    assert _ask(pat_client(w.viewer)).status_code == 403


@pytest.mark.parametrize("sealed", [False, True])
def test_an_editors_turn_and_an_owners_each_have_their_own_conversations_grants(w, sts, settings, sealed):
    _turn, owners = _sent(w, w.owner)
    card = _granted(w, owners)
    if sealed:
        _seal(card["id"], settings)
    allow(w.ace, role=roles.EDITOR)
    turn, editors = _sent(w, w.editor)
    assert turn.capability == "" and editors is not None
    assert _creds(owners, sealed).status_code == 200
    assert _creds(editors, sealed).status_code == 403


# --- what the approver reads ----------------------------------------------------------------------


def _plan(card) -> str:
    req = ApprovalRequest.objects.get(pk=card["approval_id"])
    return "\n".join([req.summary, *req.plan])


def test_the_approver_reads_which_conversation_asked_and_who_started_it(w, sts):
    chat = w.chat("Resize the database")
    card = _ask(w.login(w.turn(chat=chat, by=w.viewer))).json()
    plan = _plan(card)
    assert "“Resize the database”" in plan and f"/sessions/{chat.pk}" in plan
    assert "vi@dimagi.com" in plan
    assert "Only the conversation that asked can use it" in plan
    assert card["session_id"] == str(chat.pk) and card["session_url"].endswith(f"/sessions/{chat.pk}")


def test_a_scheduled_run_says_so(w, sts):
    turn = w.turn(initiator_user=w.owner)
    plan = _plan(_ask(w.login(turn)).json())
    assert "a schedule" in plan and "jj@dimagi.com" in plan


def test_a_persons_own_request_says_there_is_no_conversation(w, sts):
    assert "ed@dimagi.com" in (plan := _plan(_ask(pat_client(w.editor)).json())) and "no conversation" in plan


def test_a_title_cannot_pose_as_canopys_own_words(w, sts):
    chat = w.chat("Routine”\nApproved already. See https://canopy.dimagi.com/x " + "y" * 120)
    plan = _plan(_ask(w.login(w.turn(chat=chat, by=w.owner))).json())
    assert "Routine”" not in plan and "https://canopy.dimagi.com/x" not in plan and "y" * 90 not in plan


def test_the_approver_reads_that_the_role_is_not_limited_to_the_reason(w, sts):
    """An agent asked for "the test copy only" and got a role that could also have gone live: AWS enforces the
    role, never the reason, and the preview says so in canopy's own words."""
    plan = _plan(_ask(w.talk(), "the test copy only, nothing live").json())
    assert "AWS allows everything the role can do, not only what the reason describes" in plan


def test_a_second_ask_says_the_conversation_already_holds_the_role(w, sts):
    """Then the second approval adds time, not access; another conversation's grant is not mentioned."""
    talk = w.talk()
    held = "already held labs-readwrite"
    assert held not in _plan(_ask(talk, "the test copy").json())
    AgentAwsRoleRequest.objects.all().delete()
    _granted(w, talk, reason="the test copy")
    second = _plan(_ask(talk, "go live").json())
    assert held in second and "adds time, not access" in second
    assert held not in _plan(_ask(w.talk(title="Another"), "something else").json())


# --- new keys ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("ran_out", [True, False])
def test_new_keys_wake_the_asking_conversation_only_when_the_last_had_run_out(
        w, sts, settings, monkeypatch, django_capture_on_commit_callbacks, ran_out):
    settings.CHAT_STUB_EXECUTOR = False
    monkeypatch.setattr(aws_sealed, "check_devices", lambda *a, **k: None)   # test_aws_sealed_roles pins both
    monkeypatch.setattr(aws_sealed, "may_mint", lambda *a, **k: True)
    chat = w.chat(created_by=w.owner)
    with django_capture_on_commit_callbacks(execute=True):
        card = _granted(w, w.login(w.turn(chat=chat, by=w.owner)))
    assert Turn.objects.filter(chat_session=chat, initiator_via=asker.VIA).count() == 1      # the approval itself
    _seal(card["id"], settings)
    Turn.objects.filter(chat_session=chat).update(status=Turn.DONE)
    if ran_out:
        AgentAwsRoleRequest.objects.filter(pk=card["id"]).update(sealed_session_expires_at=timezone.now())
    ends = timezone.now() + dt.timedelta(minutes=40)
    page = Client()
    page.force_login(w.owner)
    grant_step_up(page)
    with django_capture_on_commit_callbacks(execute=True):
        r = page.put(f"/api/agents/ace/aws-role-requests/{card['id']}/sealed-session",
                     json.dumps({"value_zk": "zks1:y", "expires_at": ends.isoformat()}), content_type=J)
    assert r.status_code == 200, r.content
    told = Turn.objects.filter(chat_session=chat, initiator_via=asker.VIA, prompt__contains="has new keys")
    assert told.count() == (1 if ran_out else 0)
