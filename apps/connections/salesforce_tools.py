"""What canopy's Salesforce tools do beyond passing one call on: answers trimmed for a model to read, how recently an
organisation was dealt with, and Dimagi's rule for logging a meeting (ported from the chrome-sales plugin, whose
tools these replace).

HOW RECENTLY. One account's `LastActivityDate` is not it: an organisation has several accounts under several names,
and a Task, Event or open Opportunity can be newer. `relationship` reads all of them.

LOGGING A MEETING. A meeting that has started is an Event (held); one still to come is a Task of Type Meeting
(booked). It belongs on the person's open Lead, never on a Contact beside one: `Lead.Status` is where the funnel is.
And it is logged once: the same person's Event within an hour, or their Task of that day and subject, is that meeting.
A booked Task whose meeting has since happened is marked Completed instead of getting an Event beside it.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from django.utils import timezone

from . import agent_calls, services

_ID = re.compile(r"[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?")
SAME_MEETING = timedelta(hours=1)
#: canopy's Salesforce tools (`api_salesforce`) that write, and the class each needs (`mcp_catalog.CLASSES`).
WRITE_TOOLS = {
    "salesforce_create_record": "change",
    "salesforce_update_record": "change",
    "salesforce_delete_record": "delete",
    "salesforce_log_meeting": "change",
    "salesforce_convert_lead": "change",
    "salesforce_create_lead_from_contact": "change",
}
#: What a describe keeps of each field unless all of it is asked for (a whole one runs to hundreds of kilobytes).
_FIELD_KEYS = ("name", "label", "type", "referenceTo", "createable", "updateable", "nillable", "calculated")


def quoted(value: str) -> str:
    """A SOQL string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def bad(message: str) -> services.ConnectionError:
    return services.ConnectionError("bad_request", message)


def plain(value):
    """An answer without the `attributes` Salesforce puts in every record (its type and its own URL)."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k != "attributes"}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def query(who, soql: str) -> dict:
    return _page(agent_calls.call(who, "GET", "query", {"q": soql}))


def next_page(who, locator: str) -> dict:
    return _page(agent_calls.call(who, "GET", f"query/{locator}"))


def _page(body) -> dict:
    body = body if isinstance(body, dict) else {}
    return {"total": body.get("totalSize", 0), "records": plain(body.get("records") or []),
            "next_page": (body.get("nextRecordsUrl") or "").rsplit("/", 1)[-1]}


def describe(who, object_name: str, *, everything: bool) -> dict:
    body = agent_calls.call(who, "GET", f"sobjects/{object_name}/describe")
    if everything:
        return body
    fields = []
    for f in body.get("fields") or []:
        kept = {k: f[k] for k in _FIELD_KEYS if f.get(k) not in (None, [], "")}
        if f.get("picklistValues"):
            kept["values"] = [v["value"] for v in f["picklistValues"] if v.get("active", True)]
        fields.append(kept)
    return {"name": body.get("name"), "label": body.get("label"), "fields": fields,
            "child_relationships": [{"name": c["relationshipName"], "object": c["childSObject"], "field": c["field"]}
                                    for c in body.get("childRelationships") or [] if c.get("relationshipName")]}


def relationship(who, names: list[str], months: int) -> dict:
    names = [n.strip() for n in names if n.strip()]
    if not names:
        raise bad("Give at least one name.")
    found = {}
    fields = "Id, Name, Owner.Name, CreatedDate, LastActivityDate"
    for name in names:
        like = quoted(f"%{name}%").replace("_", "\\_")
        for row in query(who, f"SELECT {fields} FROM Account WHERE Name LIKE {like} LIMIT 200")["records"]:
            found[row["Id"]] = row
        if len(name) < 2:
            continue  # the text search takes no single letter
        text = re.sub(r"""([?&|!{}\[\]()^~*:\\"'+-])""", r"\\\1", name)
        hits = plain(agent_calls.call(who, "GET", "search", {
            "q": f"FIND {{{text}}} IN NAME FIELDS RETURNING Account({fields} LIMIT 200)"}))
        for row in hits.get("searchRecords") or []:
            if any(n.lower() in (row.get("Name") or "").lower() for n in names):  # it matches loosely: IDRC finds IRC
                found[row["Id"]] = row
    out = {"verdict": "net_new", "last_activity": None, "accounts": [], "won": 0, "lost": 0, "open": 0,
           "opportunities": [], "activities": []}
    if not found:
        return out
    if len(found) > 200:
        raise bad(f"{len(found)} accounts match. Use longer names.")
    ids = ", ".join(quoted(i) for i in found)
    opps = query(who, "SELECT Id, Name, StageName, Amount, CloseDate, IsWon, IsClosed, Owner.Name, Account.Name FROM "
                      f"Opportunity WHERE AccountId IN ({ids}) ORDER BY CloseDate DESC NULLS LAST LIMIT 200")["records"]
    done = []
    for kind in ("Task", "Event"):
        done += [{"object": kind, **r} for r in query(
            who, f"SELECT Id, Subject, ActivityDate, Owner.Name, Who.Name FROM {kind} WHERE AccountId IN ({ids}) "
                 "AND ActivityDate != null ORDER BY ActivityDate DESC LIMIT 5")["records"]]
    done.sort(key=lambda r: r["ActivityDate"], reverse=True)
    dates = [a.get("LastActivityDate") for a in found.values()] + [r["ActivityDate"] for r in done]
    dates += [o.get("CloseDate") for o in opps if o.get("IsClosed")]
    last = max((d for d in dates if d), default=None)
    still_open = sum(not o.get("IsClosed") for o in opps)
    cutoff = (timezone.now() - timedelta(days=round(months * 365.25 / 12))).date().isoformat()
    won = sum(bool(o.get("IsWon")) for o in opps)
    return {"verdict": "active" if still_open or (last and last >= cutoff) else "dormant", "last_activity": last,
            "accounts": list(found.values()), "won": won, "lost": len(opps) - still_open - won, "open": still_open,
            "opportunities": opps, "activities": done}


def _lead_first(who, email: str) -> tuple[str, str] | None:
    """`("Lead" | "Contact", id)` to log this address's meetings on: an open Lead, else a Contact, else None."""
    for kind, where in (("Lead", " AND IsConverted = false"), ("Contact", "")):
        found = query(who, f"SELECT Id FROM {kind} WHERE Email = {quoted(email)}{where} LIMIT 1")["records"]
        if found:
            return kind, found[0]["Id"]
    return None


def _whose_meeting(who, person_id: str, email: str) -> tuple[str, str]:
    """(record id, a note to pass on)."""
    if email:
        found = _lead_first(who, email)
        if found is None:
            raise bad(f"No Lead or Contact has the address {email}. Create a Lead first.")
        kind, rid = found
        return rid, "" if kind == "Lead" else (f"Logged on a Contact because {email} has no open Lead. Consider "
                                               "salesforce_create_lead_from_contact so this meeting counts in the "
                                               "funnel.")
    if not _ID.fullmatch(person_id):
        raise bad("Give attendee_email, or person_id: a Lead's or Contact's 15 or 18 character id.")
    if person_id.startswith("003"):  # a Contact: refuse it while the same person has an open Lead
        rows = query(who, f"SELECT Email FROM Contact WHERE Id = {quoted(person_id)}")["records"]
        email = (rows[0].get("Email") or "") if rows else ""
        found = _lead_first(who, email) if email else None
        if found and found[0] == "Lead":
            raise bad(f"{email} has an open Lead ({found[1]}), and meetings go on the Lead, not the Contact. Send "
                      f"person_id {found[1]}, or attendee_email.")
    return person_id, ""


def _already_logged(who, person_id: str, subject: str, start: datetime, held: bool) -> dict | None:
    tasks = query(who, f"SELECT Id, Subject, Status FROM Task WHERE WhoId = {quoted(person_id)} AND Type = 'Meeting' "
                       f"AND ActivityDate = {start.date().isoformat()}")["records"]
    booked = next((t for t in tasks if (t.get("Subject") or "").lower() == subject.lower()), None)
    if booked:
        if held and booked.get("Status") != "Completed":
            agent_calls.call(who, "PATCH", f"sobjects/Task/{booked['Id']}", body={"Status": "Completed"})
            return {"outcome": "marked_held", "object": "Task", "id": booked["Id"]}
        return {"outcome": "already_logged", "object": "Task", "id": booked["Id"]}
    if held:
        lo, hi = (t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start - SAME_MEETING, start + SAME_MEETING))
        events = query(who, f"SELECT Id FROM Event WHERE WhoId = {quoted(person_id)} AND StartDateTime > {lo} "
                            f"AND StartDateTime < {hi} LIMIT 1")["records"]
        if events:
            return {"outcome": "already_logged", "object": "Event", "id": events[0]["Id"]}
    return None


def log_meeting(who, m) -> dict:
    if m.start.tzinfo is None or m.end.tzinfo is None:
        raise bad("start and end need a time zone, as in 2026-08-19T14:00:00-06:00.")
    if m.end < m.start:
        raise bad("end is before start.")
    for name in ("related_to_id", "owner_id"):
        if getattr(m, name) and not _ID.fullmatch(getattr(m, name)):
            raise bad(f"{name} must be a 15 or 18 character Salesforce id.")
    agent_calls.check_class(who, "change")  # before reading anything for a write that can't be made
    person_id, note = _whose_meeting(who, m.person_id, m.attendee_email.strip())
    held = m.start < timezone.now()
    if not m.even_if_logged:
        found = _already_logged(who, person_id, m.subject, m.start, held)
        if found:
            return {**found, "person_id": person_id, "note": note}
    fields = {"Subject": m.subject, "Description": m.description, "WhoId": person_id}
    if m.related_to_id:
        fields["WhatId"] = m.related_to_id
    if m.owner_id:
        fields["OwnerId"] = m.owner_id
    if held:
        kind = "Event"
        fields |= {"StartDateTime": m.start.isoformat(), "EndDateTime": m.end.isoformat()}
        if m.location:
            fields["Location"] = m.location
    else:
        kind = "Task"
        fields |= {"ActivityDate": m.start.date().isoformat(), "Status": "Not Started", "Priority": "Normal",
                   "Type": "Meeting"}
    made = agent_calls.call(who, "POST", f"sobjects/{kind}", body=fields)
    return {"outcome": "held" if held else "booked", "object": kind, "id": (made or {}).get("id", ""),
            "person_id": person_id, "note": note}
