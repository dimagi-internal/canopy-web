"""canopy's Salesforce tools for an agent inside its run (`apps/connections/agent_calls.py`, `api_salesforce.py`).

Pinned: only an agent in a running, unconfined turn may call, and one asked by someone who doesn't run it only reads; the account is its own or the one lent to
it; the server refuses what a lend's classes don't allow; people, permissions and code are never written; a refusal
by Salesforce is an error in its own words; every write is an Event naming the run; and Dimagi's meeting rule.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from fastmcp.exceptions import ToolError
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.agents import roles
from apps.agents.models import AgentGrant
from apps.connections import server_tokens
from apps.connections.models import ConnectionGrant
from apps.events.models import Event
from apps.harness import caller_tokens
from apps.harness.models import Turn, TurnAgentToken
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp
from apps.tokens.models import PersonalToken
from tests.fixtures.connection_calls import Answer, Salesforce, TokensWorld

pytestmark = pytest.mark.django_db

INSTANCE = "https://dimagi.my.salesforce.com"
LEAD, CONTACT, ACCOUNT = "00Q5g00000AbCdEFGH", "0035g00000AbCdEFGH", "0015g00000AbCdEFGH"


def _rows(*records):
    return Answer(body={"totalSize": len(records), "done": True, "records": [
        {"attributes": {"type": "X", "url": "/x"}, **r} for r in records]})


class World(TokensWorld):
    def __init__(self):
        super().__init__()
        for a in (self.eva, self.echo):
            a.user = get_user_model().objects.create_user(username=a.slug, email=f"{a.slug}@dimagi-ai.com")
            a.save(update_fields=["user"])
        self.conn = self.shared(self.evas(), agents=[self.eva, self.echo])
        self.turns = {}

    def client(self, agent, *, capability="", status=Turn.RUNNING):
        box = self.machines[f"{agent.slug}-cloud"][0].runner
        turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_EMAIL, prompt="x", capability=capability,
                                   idempotency_key=uuid.uuid4().hex, status=status, claimed_by=box)
        raw, tok = PersonalToken.create_for_user(user=agent.user, label="turn")
        TurnAgentToken.objects.create(turn=turn, runner=box, token=tok)
        self.turns[agent.slug] = turn
        return _Caller(raw)

    def asked_by_an_editor(self, agent):
        """A whole-agent run someone on the access list asked for: it reaches canopy as them (`is_caller_scoped`)."""
        user, _ = get_user_model().objects.get_or_create(username="ed", email="ed@dimagi.com")
        AgentGrant.objects.get_or_create(agent=agent, kind=AgentGrant.PERSON, user=user, role=roles.EDITOR)
        turn = Turn.objects.create(
            agent=agent, origin=Turn.ORIGIN_API, prompt="x", idempotency_key=uuid.uuid4().hex, status=Turn.RUNNING,
            initiator_user=user, initiator_kind="user", initiator_assurance="session")
        self.turns[agent.slug] = turn
        return turn, _Caller(caller_tokens.mint(turn, scoped=True))

    def lend(self, agent, *classes):
        ConnectionGrant.objects.filter(connection=self.conn, agent=agent).update(tool_classes=list(classes))


class _Caller:
    def __init__(self, raw):
        self.c, self.h = Client(), {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def get(self, path, **q):
        return self.c.get(f"/api/salesforce/{path}", q, **self.h)

    def send(self, method, path, body=None):
        return getattr(self.c, method)(f"/api/salesforce/{path}", json.dumps(body or {}),
                                       content_type="application/json", **self.h)


@pytest.fixture
def w():
    with mock.patch.object(server_tokens, "access",
                           return_value=server_tokens.Access("00D!secret", INSTANCE, "digest")):
        yield World()


def _error(r):
    return r.status_code, r.json()["error"]


# ---- who may call, and as which account ----------------------------------------------------------------------------

def test_an_agent_queries_on_its_own_connection_without_the_attributes(w):
    with Salesforce(_rows({"Id": LEAD, "Owner": {"attributes": {}, "Name": "Jo"}})) as sf:
        r = w.client(w.eva).get("query", soql="SELECT Id FROM Lead")
    assert r.status_code == 200, r.content
    assert r.json() == {"total": 1, "records": [{"Id": LEAD, "Owner": {"Name": "Jo"}}], "next_page": ""}
    assert sf.bearer() == "Bearer 00D!secret" and sf.calls[0]["url"].startswith(f"{INSTANCE}/services/data/")
    assert b"00D!secret" not in r.content


def test_a_finished_or_confined_run_a_stored_token_and_a_person_are_refused(w):
    raw, _ = PersonalToken.create_for_user(user=w.eva.user, label="stored")
    persons, _ = PersonalToken.create_for_user(user=w.person, label="cli")
    with Salesforce() as sf:
        for who in (w.client(w.eva, status=Turn.DONE), w.client(w.eva, capability="page"), _Caller(raw),
                    _Caller(persons)):
            assert _error(who.get("query", soql="SELECT Id FROM Lead")) == (403, "not_in_a_run")
    assert sf.calls == []


def test_a_run_someone_else_asked_for_reads_and_never_writes(w):
    w.lend(w.echo, "read", "change", "delete")
    turn, ed = w.asked_by_an_editor(w.echo)
    assert caller_tokens.is_caller_scoped(turn)
    assert ed.get("account").json() == {
        "account": w.conn.account_label, "whose": "lent", "held_by": "eva", "may": ["read"]}
    with Salesforce(_rows({"Id": LEAD})) as sf:
        assert ed.get("query", soql="SELECT Id FROM Lead").json()["total"] == 1
        assert ed.send("patch", f"records/Lead/{LEAD}", {"fields": {"Title": "x"}}).status_code == 403
        assert len(sf.calls) == 1


def test_it_reads_through_the_mcp_server_too(w):
    turn, _ = w.asked_by_an_editor(w.echo)
    access = async_to_sync(CanopyPATVerifier().verify_token)(caller_tokens.mint(turn, scoped=True))
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        got = async_to_sync(mcp.call_tool)("salesforce_account", {}).structured_content
        with pytest.raises(ToolError):
            async_to_sync(mcp.call_tool)("salesforce_delete_record", {"object_name": "Lead", "record_id": LEAD})
    finally:
        auth_context_var.reset(tok)
    assert "read" in json.dumps(got) and w.conn.account_label in json.dumps(got)


def test_it_stops_with_the_run_the_lend_or_the_persons_access(w):
    turn, ed = w.asked_by_an_editor(w.echo)
    ask = lambda: _error(ed.get("query", soql="SELECT Id FROM Lead"))  # noqa: E731
    with Salesforce() as sf:
        w.lend(w.echo)
        assert ask() == (403, "tool_not_given")
        w.lend(w.echo, "read")
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, finished_at=timezone.now())
        assert ask() == (403, "not_in_a_run")
        Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, finished_at=None)
        AgentGrant.objects.filter(agent=w.echo).delete()
        assert ask() == (403, "not_in_a_run")
    assert sf.calls == []


def test_an_agent_with_no_connection_is_told_who_can_give_it_one(w):
    ConnectionGrant.objects.filter(agent=w.echo).delete()
    w.conn.grants.all().delete()
    r = w.client(w.echo).get("account")
    assert _error(r) == (409, "not_connected") and "An admin of echo" in r.json()["detail"]


def test_account_says_whose_it_is_and_what_it_may_do(w):
    assert w.client(w.eva).get("account").json() == {
        "account": w.conn.account_label, "whose": "own", "held_by": "eva", "may": ["read", "change", "delete"]}
    assert w.client(w.echo).get("account").json() == {
        "account": w.conn.account_label, "whose": "lent", "held_by": "eva", "may": ["read"]}


# ---- what a lend allows, checked here -------------------------------------------------------------------------------

def test_a_lend_reads_until_it_is_given_more(w):
    echo = w.client(w.echo)
    with Salesforce(_rows()) as sf:
        assert echo.get("query", soql="SELECT Id FROM Lead").status_code == 200
        assert _error(echo.send("patch", f"records/Lead/{LEAD}", {"fields": {"Title": "x"}})) == (403, "tool_not_given")
        assert _error(echo.send("post", "meetings", _meeting(1))) == (403, "tool_not_given")
        assert len(sf.calls) == 1
    w.lend(w.echo, "read", "change")
    with Salesforce(Answer(204, raw=b"")) as sf:
        assert echo.send("patch", f"records/Lead/{LEAD}", {"fields": {"Title": "x"}}).json()["done"] == "updated"
        assert _error(echo.send("delete", f"records/Lead/{LEAD}")) == (403, "tool_not_given")
        assert len(sf.calls) == 1


def test_people_and_permissions_are_never_written(w):
    with Salesforce() as sf:
        r = w.client(w.eva).send("post", "records/PermissionSetAssignment", {"fields": {"AssigneeId": "x"}})
    assert _error(r) == (403, "not_allowed") and sf.calls == []


def test_a_write_is_an_event_naming_the_run_and_a_refusal_is_in_salesforces_words(w):
    eva = w.client(w.eva)
    with Salesforce(Answer(201, {"id": ACCOUNT, "success": True})):
        r = eva.send("post", "records/Account", {"fields": {"Name": "Acme"}})
    assert r.json() == {"object": "Account", "id": ACCOUNT, "done": "created"}
    seen = [e for e in Event.objects.all() if f"run:{w.turns['eva'].pk}" in json.dumps(e.payload, default=str)]
    assert len(seen) == 1 and "Acme" not in json.dumps(seen[0].payload, default=str)
    with Salesforce(Answer(400, [{"message": "Name is required", "errorCode": "REQUIRED_FIELD_MISSING"}])):
        r = eva.send("post", "records/Account", {"fields": {"Site": "x"}})
    assert _error(r) == (422, "provider_refused")
    assert "Name is required (REQUIRED_FIELD_MISSING)" in r.json()["detail"]


# ---- reads -------------------------------------------------------------------------------------------------------------

def test_the_next_page_and_only_one_of_the_two(w):
    eva = w.client(w.eva)
    more = f"/services/data/v65.0/query/{LEAD[:15]}-2000"
    with Salesforce(Answer(body={"totalSize": 2001, "records": [], "nextRecordsUrl": more}), _rows()) as sf:
        page = eva.get("query", soql="SELECT Id FROM Lead").json()["next_page"]
        assert page == f"{LEAD[:15]}-2000"
        assert eva.get("query", next_page=page).status_code == 200
    assert sf.calls[1]["url"].endswith(more)
    assert _error(eva.get("query")) == (422, "bad_request")


def test_describe_is_trimmed_and_a_report_takes_filters(w):
    eva = w.client(w.eva)
    body = {"name": "Lead", "label": "Lead", "urls": {"a": "b"}, "fields": [
        {"name": "Status", "label": "Status", "type": "picklist", "updateable": True, "digits": 0, "soapType": "x",
         "picklistValues": [{"value": "New", "active": True}, {"value": "Old", "active": False}]}],
        "childRelationships": [{"relationshipName": None, "childSObject": "A", "field": "f"},
                               {"relationshipName": "Tasks", "childSObject": "Task", "field": "WhoId"}]}
    with Salesforce(Answer(body=body)):
        assert eva.get("objects/Lead").json()["answer"] == {
            "name": "Lead", "label": "Lead",
            "fields": [{"name": "Status", "label": "Status", "type": "picklist", "updateable": True, "values": ["New"]}],
            "child_relationships": [{"name": "Tasks", "object": "Task", "field": "WhoId"}]}
    with Salesforce(Answer(body={"factMap": {}})) as sf:
        assert eva.get("reports/00O5g00000AbCdEFGH", where=["STATUS=New"]).status_code == 200
    assert sf.calls[0]["method"] == "POST"
    assert sf.calls[0]["json"]["reportMetadata"]["reportFilters"] == [
        {"column": "STATUS", "operator": "equals", "value": "New"}]


def _hits(*records):
    return Answer(body={"searchRecords": list(records)})


def _ago(days):
    return (timezone.now() - timedelta(days=days)).date().isoformat()


def test_an_organisation_is_active_when_any_of_its_accounts_was_touched(w):
    hq = {"Id": ACCOUNT, "Name": "IDRC", "LastActivityDate": _ago(1500)}
    full = {"Id": ACCOUNT[:-1] + "J", "Name": "Int'l Research (IDRC Africa)", "LastActivityDate": None}
    other = {"Id": ACCOUNT[:-1] + "K", "Name": "IRC"}
    lost = {"Name": "Old", "IsClosed": True, "IsWon": False, "CloseDate": _ago(1400)}
    with Salesforce(_rows(hq), _hits(full, other), _rows(lost), _rows({"Id": "t", "ActivityDate": _ago(30)}),
                    _rows()) as sf:
        r = w.client(w.eva).get("relationship", name=["IDRC"]).json()
    assert (r["verdict"], r["last_activity"], r["won"], r["lost"], r["open"]) == ("active", _ago(30), 0, 1, 0)
    assert [a["Name"] for a in r["accounts"]] == [hq["Name"], full["Name"]]
    assert full["Id"] in _soql(sf.calls[2]) and other["Id"] not in _soql(sf.calls[2])


def test_an_organisation_is_dormant_new_or_kept_active_by_an_open_opportunity(w):
    eva = w.client(w.eva)
    old = {"Id": ACCOUNT, "Name": "O'Neil_Fund", "LastActivityDate": _ago(900)}
    with Salesforce(_rows(old), _hits(), _rows(), _rows(), _rows()) as sf:
        assert eva.get("relationship", name=["O'Neil_Fund"]).json()["verdict"] == "dormant"
    assert "LIKE '%O\\'Neil\\_Fund%'" in _soql(sf.calls[0]) and "FIND {O\\'Neil_Fund}" in _soql(sf.calls[1])
    with Salesforce(_rows(old), _hits(), _rows({"IsClosed": False, "CloseDate": _ago(800)}), _rows(), _rows()):
        assert eva.get("relationship", name=["O'Neil_Fund"]).json()["verdict"] == "active"
    with Salesforce(_rows(), _hits()):
        r = eva.get("relationship", name=["Nobody"]).json()
    assert (r["verdict"], r["accounts"]) == ("net_new", [])


# ---- logging a meeting -------------------------------------------------------------------------------------------------

def _meeting(hours, **kw):
    start = timezone.now() + timedelta(hours=hours)
    return {"subject": "Intro O'Neil", "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
            "attendee_email": "o'neil@example.org", **kw}


def _soql(call):
    return parse_qs(urlparse(call["url"]).query)["q"][0]


def test_a_past_meeting_is_an_event_on_the_open_lead(w):
    with Salesforce(_rows({"Id": LEAD}), _rows(), _rows(), Answer(201, {"id": "00U5g00000AbCdEFGH"})) as sf:
        r = w.client(w.eva).send("post", "meetings", _meeting(-3))
    assert r.status_code == 200, r.content
    assert (r.json()["outcome"], r.json()["object"], r.json()["person_id"]) == ("held", "Event", LEAD)
    assert "o\\'neil@example.org" in _soql(sf.calls[0]) and "IsConverted = false" in _soql(sf.calls[0])
    assert sf.calls[-1]["url"].endswith("sobjects/Event") and sf.calls[-1]["json"]["WhoId"] == LEAD


def test_a_coming_meeting_is_a_booked_task_and_a_contact_only_person_gets_a_note(w):
    with Salesforce(_rows(), _rows({"Id": CONTACT}), _rows(), Answer(201, {"id": "00T5g00000AbCdEFGH"})) as sf:
        r = w.client(w.eva).send("post", "meetings", _meeting(48)).json()
    assert (r["outcome"], r["object"], r["person_id"]) == ("booked", "Task", CONTACT) and "no open Lead" in r["note"]
    assert sf.calls[-1]["json"]["Type"] == "Meeting"


def test_a_booked_meeting_that_has_happened_is_marked_not_logged_twice(w):
    booked = {"Id": "00T5g00000AbCdEFGH", "Subject": "intro o'neil", "Status": "Not Started"}
    with Salesforce(_rows({"Id": LEAD}), _rows(booked), Answer(204, raw=b"")) as sf:
        r = w.client(w.eva).send("post", "meetings", _meeting(-3)).json()
    assert r["outcome"] == "marked_held" and [c["method"] for c in sf.calls] == ["GET", "GET", "PATCH"]


def test_a_contact_beside_an_open_lead_is_refused_and_a_time_needs_its_zone(w):
    eva = w.client(w.eva)
    with Salesforce(_rows({"Email": "a@b.org"}), _rows({"Id": LEAD})) as sf:
        r = eva.send("post", "meetings", _meeting(-3, attendee_email="", person_id=CONTACT))
        assert _error(r) == (422, "bad_request") and LEAD in r.json()["detail"]
        assert {c["method"] for c in sf.calls} == {"GET"}
    r = eva.send("post", "meetings", _meeting(-3, start="2026-08-19T14:00:00", end="2026-08-19T15:00:00"))
    assert _error(r) == (422, "bad_request") and "time zone" in r.json()["detail"]


# ---- they are tools ----------------------------------------------------------------------------------------------------

@pytest.mark.guard
def test_every_route_is_a_tool_agents_have():
    from apps.mcp.api_tools import api_schema, tool_spec
    names = {op["operationId"] for item in tool_spec(api_schema())["paths"].values() for op in item.values()
             if "salesforce" in op.get("tags", [])}
    assert names == {f"salesforce_{n}" for n in (
        "account", "query", "search", "relationship", "describe", "report", "dashboard", "create_record", "update_record",
        "delete_record", "log_meeting", "convert_lead", "create_lead_from_contact")}
