"""`/api/salesforce/`: canopy's own Salesforce tools, for an agent inside its run.

Each route is an MCP tool of the same name on the canopy-web server every agent already has. They use the agent's own
Salesforce connection or the one lent to it, and a lend's classes decide which work (`agent_calls`): reads need
`read`, creating and updating `change`, deleting `delete`. A run asked for by someone
who doesn't run the agent only reads (`caller_tokens.reading_run`). People at a screen use `connections/salesforce/request`.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from django.http import HttpRequest
from ninja import Query, Router
from pydantic import Field

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.common.schemas import StrictModel

from . import agent_calls, services
from . import salesforce_tools as tools
from .problems import problem_for_call

router = Router(auth=session_auth, tags=["salesforce"])

_REFUSED = refusals(403, 409, 422)
ID = r"^[A-Za-z0-9]{15}([A-Za-z0-9]{3})?$"
OBJECT = r"^[A-Za-z][A-Za-z0-9_]*$"


class SalesforceAccountOut(StrictModel):
    account: str = Field(description="The Salesforce username calls are made as.")
    whose: Literal["own", "lent", "person"] = Field(
        description="`own`: this agent's. `lent`: another's, lent to it. `person`: lent for now by whoever started "
                    "this run.")
    held_by: str = Field(description="The agent (or person) whose connection it is.")
    may: list[str] = Field(description="What it may be used for here: `read`, `change`, `delete`.")


class SalesforceRowsOut(StrictModel):
    total: int = Field(description="How many records match, on every page.")
    records: list[dict[str, Any]]
    next_page: str = Field(description="Send as `next_page` for more. Empty on the last page.")


class SalesforceRelationshipOut(StrictModel):
    verdict: Literal["net_new", "dormant", "active"] = Field(
        description="`net_new`: no account matches. `active`: an open opportunity, or activity within `months`. "
                    "`dormant`: neither.")
    last_activity: str | None = Field(description="The newest activity or closed opportunity on any of the accounts.")
    accounts: list[dict[str, Any]] = Field(description="Every account whose name holds one of the names. Check them: "
                                                       "another organisation's name can hold it too.")
    won: int
    lost: int
    open: int
    opportunities: list[dict[str, Any]]
    activities: list[dict[str, Any]] = Field(description="The latest five Tasks and five Events.")


class SalesforceRecordIn(StrictModel):
    fields: dict[str, Any] = Field(min_length=1, description="Field API names to values.")
    allow_duplicates: bool = Field(default=False, description="Save even when the org's duplicate rules would stop it.")


class SalesforceSavedOut(StrictModel):
    object: str
    id: str
    done: Literal["created", "updated", "deleted"]


class SalesforceMeetingIn(StrictModel):
    subject: str = Field(min_length=1, max_length=255, description="The calendar event's title.")
    start: datetime = Field(description="With its time zone: 2026-08-19T14:00:00-06:00.")
    end: datetime
    attendee_email: str = Field(default="", max_length=254,
                                description="The other person's address. Best: their open Lead is found for you.")
    person_id: str = Field(default="", description="Their Lead (or Contact) id, instead of attendee_email.")
    related_to_id: str = Field(default="", description="An Account or Opportunity id to relate it to.")
    description: str = Field(default="", max_length=32000)
    location: str = Field(default="", max_length=255, description="Kept only for a meeting already held.")
    owner_id: str = Field(default="", description="The User whose meeting it was. Without it the activity belongs to "
                                                  "the account the call is made as.")
    even_if_logged: bool = Field(default=False, description="Log it again although it is already there.")


class SalesforceMeetingOut(StrictModel):
    outcome: Literal["held", "booked", "marked_held", "already_logged"]
    object: str
    id: str
    person_id: str
    note: str


class SalesforceConvertIn(StrictModel):
    conversion_outcome: str = Field(min_length=1, description="As set up in Salesforce, such as `Converted`.")
    opportunity_name: str | None = None
    existing_account_id: str | None = Field(default=None, pattern=ID)
    existing_contact_id: str | None = Field(default=None, pattern=ID)
    contact_status: str | None = None
    gsp_primary_contact: bool | None = None
    disposition_notes: str | None = None
    re_engagement_pathway: str | None = None
    re_engage_date: str | None = None


class SalesforceLeadFromContactIn(StrictModel):
    allow_duplicates: bool = Field(default=False, description="Make it even when the flow finds a duplicate.")


class SalesforceAnswerOut(StrictModel):
    answer: Any = Field(description="Salesforce's own JSON answer.")


def _said(fn):
    """`fn(who)` for the calling run's agent, with a refusal as its problem."""
    def run(request: HttpRequest):
        try:
            return fn(agent_calls.caller(request, "salesforce"))
        except services.ConnectionError as exc:
            raise problem_for_call(exc) from None
    return run


@router.get("/account", response={200: SalesforceAccountOut, **_REFUSED}, summary="My Salesforce account and what I may do")
@gate("agent-login", "caller-token")
def salesforce_account(request: HttpRequest) -> dict:
    """Which Salesforce account this agent's calls are made as, and whether it may read, change or delete. Calls
    nothing at Salesforce. 409 `not_connected` when the agent has none."""
    return _said(lambda who: {"account": who.account_label, "whose": who.whose, "held_by": who.held_by,
                              "may": [c for c in who.classes if c != "reach"]})(request)


@router.get("/query", response={200: SalesforceRowsOut, **_REFUSED}, summary="Run a SOQL query in Salesforce")
@gate("agent-login", "caller-token")
def salesforce_query(request: HttpRequest, soql: str = Query("", max_length=20000),
                     next_page: str = Query("", max_length=60)) -> dict:
    """Send `soql`, or `next_page` from the answer before. Reports and dashboards are records too: find one with
    `SELECT Id, Name, FolderName FROM Report WHERE Name LIKE '%Pipeline%'` (`Dashboard` has `Title`)."""
    def run(who):
        if bool(soql) == bool(next_page):
            raise tools.bad("Send soql or next_page, one of them.")
        return tools.query(who, soql) if soql else tools.next_page(who, next_page)
    return _said(run)(request)


@router.get("/search", response={200: SalesforceAnswerOut, **_REFUSED}, summary="Search Salesforce text (SOSL)")
@gate("agent-login", "caller-token")
def salesforce_search(request: HttpRequest, sosl: str = Query(..., min_length=1, max_length=20000)) -> dict:
    """Search across objects, as in `FIND {Acme} IN NAME FIELDS RETURNING Account(Id, Name), Contact(Id, Name)`."""
    return _said(lambda who: {"answer": tools.plain(agent_calls.call(who, "GET", "search", {"q": sosl}))})(request)


@router.get("/relationship", response={200: SalesforceRelationshipOut, **_REFUSED},
            summary="How recently an organisation was dealt with")
@gate("agent-login", "caller-token")
def salesforce_relationship(request: HttpRequest,
                            name: list[str] = Query(..., min_length=1, max_length=6, description="Its names: send both "
                                                    "the acronym and the full name."),
                            months: int = Query(24, ge=1, le=120)) -> dict:
    """Whether an organisation is new to us, dormant or active, with its accounts, opportunities and latest activity.
    It looks across every matching account, and at Tasks, Events and Opportunities: one account's `LastActivityDate`
    misses those."""
    return _said(lambda who: tools.relationship(who, name, months))(request)


@router.get("/objects/{object_name}", response={200: SalesforceAnswerOut, **_REFUSED},
            summary="A Salesforce object's fields and relationships")
@gate("agent-login", "caller-token")
def salesforce_describe(request: HttpRequest, object_name: str, everything: bool = False) -> dict:
    """Each field's name, label, type, picklist values and whether it can be set, and the child relationships. With
    `everything`, Salesforce's whole description, which is very large."""
    return _said(lambda who: {"answer": tools.describe(who, object_name, everything=everything)})(request)


@router.get("/reports/{report_id}", response={200: SalesforceAnswerOut, **_REFUSED}, summary="Run a Salesforce report")
@gate("agent-login", "caller-token")
def salesforce_report(request: HttpRequest, report_id: str, describe_only: bool = False,
                      where: list[str] = Query([], description="`COLUMN=value`, each replacing the report's own "
                                                               "filters.")) -> dict:
    """The report's results. `describe_only` gives its columns, filters and groupings instead."""
    def run(who):
        path = f"analytics/reports/{report_id}"
        if describe_only:
            return {"answer": agent_calls.call(who, "GET", f"{path}/describe")}
        if not where:
            return {"answer": agent_calls.call(who, "GET", path, {"includeDetails": "true"})}
        pairs = [w.partition("=") for w in where]
        if any(not (column and eq) for column, eq, _ in pairs):
            raise tools.bad("Each `where` is COLUMN=value.")
        body = {"reportMetadata": {"reportFilters": [{"column": c, "operator": "equals", "value": v}
                                                     for c, _, v in pairs]}}
        return {"answer": agent_calls.call(who, "POST", path, {"includeDetails": "true"}, body)}
    return _said(run)(request)


@router.get("/dashboards/{dashboard_id}", response={200: SalesforceAnswerOut, **_REFUSED},
            summary="A Salesforce dashboard's data")
@gate("agent-login", "caller-token")
def salesforce_dashboard(request: HttpRequest, dashboard_id: str, describe_only: bool = False) -> dict:
    """Each component's data as of the dashboard's last refresh. `describe_only` gives its layout and filters."""
    path = f"analytics/dashboards/{dashboard_id}" + ("/describe" if describe_only else "")
    return _said(lambda who: {"answer": agent_calls.call(who, "GET", path)})(request)


@router.post("/records/{object_name}", response={200: SalesforceSavedOut, **_REFUSED},
             summary="Create a Salesforce record")
@gate("agent-login", kind="action")
def salesforce_create_record(request: HttpRequest, object_name: str, payload: SalesforceRecordIn) -> dict:
    """Create one record, such as an Account with `{"Name": "Acme"}`. For a meeting use `salesforce_log_meeting`.
    Salesforce's own validation message comes back when it refuses."""
    def run(who):
        made = agent_calls.call(who, "POST", f"sobjects/{object_name}", body=payload.fields,
                                allow_duplicates=payload.allow_duplicates)
        return {"object": object_name, "id": (made or {}).get("id", ""), "done": "created"}
    return _said(run)(request)


@router.patch("/records/{object_name}/{record_id}", response={200: SalesforceSavedOut, **_REFUSED},
              summary="Update a Salesforce record")
@gate("agent-login", kind="action")
def salesforce_update_record(request: HttpRequest, object_name: str, record_id: str,
                             payload: SalesforceRecordIn) -> dict:
    """Change only the fields you send. To retire a real contact who left, set `Contact_Status_Reason__c` to
    `Left the organization` here rather than deleting them: their history stays."""
    def run(who):
        agent_calls.call(who, "PATCH", f"sobjects/{object_name}/{record_id}", body=payload.fields,
                         allow_duplicates=payload.allow_duplicates)
        return {"object": object_name, "id": record_id, "done": "updated"}
    return _said(run)(request)


@router.delete("/records/{object_name}/{record_id}", response={200: SalesforceSavedOut, **_REFUSED},
               summary="Delete a Salesforce record")
@gate("agent-login", kind="action")
def salesforce_delete_record(request: HttpRequest, object_name: str, record_id: str) -> dict:
    """Move it to Salesforce's Recycle Bin, which empties after about 15 days. Only for a duplicate, a test or junk;
    to retire a real contact, update them instead."""
    def run(who):
        agent_calls.call(who, "DELETE", f"sobjects/{object_name}/{record_id}")
        return {"object": object_name, "id": record_id, "done": "deleted"}
    return _said(run)(request)


@router.post("/meetings", response={200: SalesforceMeetingOut, **_REFUSED}, summary="Log a meeting in Salesforce")
@gate("agent-login", kind="action")
def salesforce_log_meeting(request: HttpRequest, payload: SalesforceMeetingIn) -> dict:
    """Log a calendar meeting once, on the right record. One that has started is an Event (`held`); one to come is a
    Task (`booked`). It goes on the person's open Lead when they have one. Running it again over the same calendar
    is safe: `already_logged`, or `marked_held` when a booked meeting has since happened."""
    return _said(lambda who: tools.log_meeting(who, payload))(request)


@router.post("/leads/{lead_id}/convert", response={200: SalesforceAnswerOut, **_REFUSED},
             summary="Convert a Salesforce Lead")
@gate("agent-login", kind="action")
def salesforce_convert_lead(request: HttpRequest, lead_id: str, payload: SalesforceConvertIn) -> dict:
    """Convert a Lead the way Dimagi's Salesforce does it (its own `convert-lead` service sets the fields), into a new
    or an existing Account and Contact."""
    names = {"conversion_outcome": "conversionOutcome", "opportunity_name": "opportunityName",
             "existing_account_id": "existingAccountId", "existing_contact_id": "existingContactId",
             "contact_status": "contactStatus", "gsp_primary_contact": "gspPrimaryContact",
             "disposition_notes": "dispositionNotes", "re_engagement_pathway": "reEngagementPathway",
             "re_engage_date": "reEngageDate"}
    def run(who):
        _an_id("lead_id", lead_id)
        body = {names[k]: v for k, v in payload.model_dump(exclude_none=True).items()}
        return {"answer": agent_calls.call(who, "POST", "apexrest/convert-lead", body={"leadId": lead_id, **body})}
    return _said(run)(request)


@router.post("/contacts/{contact_id}/lead", response={200: SalesforceAnswerOut, **_REFUSED},
             summary="Create a Lead from a Salesforce Contact")
@gate("agent-login", kind="action")
def salesforce_create_lead_from_contact(request: HttpRequest, contact_id: str,
                                        payload: SalesforceLeadFromContactIn) -> dict:
    """Run Dimagi's own "Create Lead from Contact" flow. When it finds a duplicate it makes nothing: the answer has an
    empty `NewLeadID` and `isDuplicate` true."""
    def run(who):
        _an_id("contact_id", contact_id)
        body = {"inputs": [{"contactId": contact_id, "allowDuplicates": payload.allow_duplicates}]}
        return {"answer": agent_calls.call(who, "POST", "actions/custom/flow/Lead_Create_Lead_from_Contact_Core",
                                           body=body)}
    return _said(run)(request)


def _an_id(name: str, value: str) -> None:
    if not tools._ID.fullmatch(value):
        raise tools.bad(f"{name} must be a 15 or 18 character Salesforce id.")
