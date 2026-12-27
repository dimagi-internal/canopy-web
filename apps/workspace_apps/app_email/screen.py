"""What the Email screen shows: every message the app can send, as it would read, and what became of each."""
from __future__ import annotations

import datetime as dt
from uuid import uuid4

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from apps.workspaces import permissions as perms

from .. import access
from ..models import AppEmail, AppInstallation, AppRecord
from . import checks, control, outbox, words

SAMPLE_LINK = "https://canopy.example/private-link"
#: Findings about the sample record, not about the message.
_OF_THE_SAMPLE = {"address", "address_test", "past"}


def emails_of(m: dict) -> list[tuple[str, int, dict, dict]]:
    """(action, index, the action, the effect) of every email the app can send."""
    return [(name, i, a, e) for name, a in m["actions"].items() for i, e in enumerate(a.get("effects") or [])]


def who_sets_it_off(a: dict) -> str:
    return {"public": "a visitor on the public page", "link": "the person holding a private link",
            "member": "any member"}.get(a["role"], f"someone with the {a['role'].replace('_', ' ')} role")


def who_gets_it(m: dict, a: dict, e: dict) -> str:
    if e.get("audience"):
        return e["audience"].removeprefix("to ")
    if e.get("to_param"):
        return "an address the person types"
    fields = m["collections"][a["collection"]]["fields"]
    head = e["to_field"].partition(".")[0]
    return f"the address in “{fields[head].get('label', head)}”"


def _made_up(inst: AppInstallation, space: str, m: dict, collection: str) -> AppRecord:
    """A record for a collection the app ships no sample of. Never saved."""
    data = {}
    for k, f in m["collections"][collection]["fields"].items():
        kind = f["type"]
        if kind == "ref":
            other = AppRecord.objects.filter(installation=inst, space=space, collection=f["collection"]).first()
            data[k] = other.pk if other else None
        else:
            data[k] = {"email": "ada@example.org", "date": (timezone.localdate() + dt.timedelta(days=7)).isoformat(),
                       "number": 30, "bool": False, "enum": (f.get("options") or [None])[0], "url": SAMPLE_LINK,
                       "text": "Ada Lovelace" if "name" in k else f"({f.get('label', k)})",
                       "longtext": f"({f.get('label', k)})"}.get(kind)
    return AppRecord(installation=inst, space=space, collection=collection, data=data)


def samples(inst: AppInstallation, m: dict) -> dict[tuple[str, int], dict]:
    """Each email written from the app's own made-up records, in a scratch copy thrown away after."""
    from .. import services  # noqa: PLC0415 — services writes through this package

    out: dict[tuple[str, int], dict] = {}
    space = f"check-email-{uuid4().hex[:8]}"
    with transaction.atomic():
        try:
            services.seed(inst, space, m)
        except Exception:  # noqa: BLE001 — an app whose sample records are broken still shows its wording
            transaction.set_rollback(True)
            return {}
        for name, i, a, e in emails_of(m):
            recs = list(AppRecord.objects.filter(installation=inst, space=space, collection=a["collection"])[:50])
            recs = recs or [_made_up(inst, space, m, a["collection"])]
            fixed = {k: v for k, v in (a.get("set") or {}).items() if not str(v).startswith("$") and v is not None}
            best = None
            for rec in recs:
                rec.data = {**rec.data, **fixed}
                ctx, got = outbox.written(inst, m, name, i, rec, {}, link=SAMPLE_LINK if e.get("link") else "")
                reasons = [r for r in got["reasons"] if r.code not in _OF_THE_SAMPLE]
                to = ", ".join(outbox._addresses(ctx, e)) if e.get("to_field") else ""
                found = {"to": to, "subject": got["subject"], "body": got["body"], "invite": bool(got["ics"]),
                         "problems": [r.out() for r in reasons]}
                if best is None or len(reasons) < len(best["problems"]):
                    best = found
                if not reasons:
                    break
            if best:
                out[(name, i)] = best
        transaction.set_rollback(True)
    return out


def messages(inst: AppInstallation, m: dict) -> list[dict]:
    rows = {(a.action, a.effect): a for a in inst.email_approvals.select_related("approved_by")}
    shown = samples(inst, m)
    out = []
    for name, i, a, e in emails_of(m):
        row, now_is = rows.get((name, i)), words.digest(inst, m, name, i)
        gate = e.get("enabled_setting")
        ok = row is not None and row.digest == now_is
        out.append({
            "action": name, "effect": i, "name": e.get("name") or a["label"], "action_label": a["label"],
            "to": who_gets_it(m, a, e), "set_off_by": who_sets_it_off(a), "outside": a["role"] in words.OUTSIDE,
            "own_words": bool(e.get("subject_param") or e.get("body_param")), "bulk": bool(a.get("bulk")),
            "delayable": bool(e.get("delay_param")), "why": words.why(m, name, e),
            "setting": gate or "", "setting_on": bool(words.setting(m, gate)) if gate else True,
            "subject": words.template(m, e, "subject"), "body": words.template(m, e, "body"),
            "sample": shown.get((name, i)), "digest": now_is,
            "state": "stopped" if row and row.stopped else "paused" if row and row.paused_reason
            else "approved" if ok else "changed" if row and row.digest else "new",
            "paused_reason": row.paused_reason if row else "",
            "approved_by": row.approved_by.email if ok and row.approved_by else "",
            "approved_at": row.approved_at if ok else None})
    return out


def may_turn_on(user, inst: AppInstallation) -> bool:
    """An admin who is a person: never an agent's own login."""
    return access.may_manage(user, inst.workspace_id) and not hasattr(user, "agent_identity")


def reply_to_problem(address: str, inst: AppInstallation, user) -> str:
    """Why `address` cannot be an app's reply-to, or "". Someone must read it: a member, or a mailbox at the
    domain of the admin who names it."""
    from django.contrib.auth.models import User  # noqa: PLC0415 — models: not ready when apps.py loads this package

    if not checks.well_formed(address):
        return "write one whole email address"
    host = address.rpartition("@")[2]
    if host == user.email.lower().rpartition("@")[2]:
        return ""
    who = User.objects.filter(email__iexact=address, is_active=True).first()
    if who is not None and perms.can(who, inst.workspace_id, perms.READ) and not hasattr(who, "agent_identity"):
        return ""
    return "replies must reach a person here: use a member's address, or one at your own email domain"


def overview(inst: AppInstallation, m: dict, user) -> dict:
    app, ws, server = control.app_row(inst), control.workspace_row(inst.workspace_id), control.server_off()
    now = timezone.now()
    counts = dict(AppEmail.objects.filter(installation=inst, kind=AppEmail.APP).values_list("state")
                  .annotate(n=Count("id")).order_by())
    return {
        "server_off": server.text if server else "",
        "workspace_on": ws is None or ws.on, "on": bool(app and app.on),
        "paused_reason": app.paused_reason if app else "", "reply_to": app.reply_to if app else "",
        "changed_by": app.changed_by.email if app and app.changed_by else "",
        "changed_at": app.changed_at if app and app.changed_by else None,
        "may_turn_on": may_turn_on(user, inst), "may_stop_workspace": access.may_manage(user, inst.workspace_id),
        "messages": messages(inst, m),
        "counts": {s: counts.get(s, 0) for s, _ in AppEmail.STATES},
        "sent_today": AppEmail.objects.filter(installation=inst, state__in=AppEmail.WENT,
                                              claimed_at__gte=now - control.DAY).count(),
        "limits": control.limits(inst),
        "sender": f"{inst.name}, {inst.workspace.display_name} (via Canopy)"}


def listed(inst: AppInstallation, m: dict, user, *, states: list[str], limit: int, before: int | None) -> list[dict]:
    """The outbox, newest first. Who an email is to and what it says show only to a person whose app role reads
    the record it is about."""
    from .. import services  # noqa: PLC0415 — services writes through this package

    qs = AppEmail.objects.filter(installation=inst).select_related("actor", "released_by")
    if states:
        qs = qs.filter(state__in=states)
    if before:
        qs = qs.filter(pk__lt=before)
    if AppEmail.QUEUED in states:
        qs = qs.order_by("send_at", "pk")
    roles = access.roles_for(user, inst, m)
    scope = services.scope_for(inst, m, services.LIVE, user, roles)
    out = []
    for row in qs[:limit]:
        spec = m["collections"].get(row.collection)
        may = row.kind != AppEmail.APP or bool(
            spec and services.may_read(spec, roles) and (row.record_id is None or scope is None
                                                         or scope.sees(row.collection, row.record_id)))
        soft = all(not r["hard"] or r["code"] in outbox.DYNAMIC for r in row.reasons)
        out.append({
            "id": row.pk, "state": row.state, "status": outbox.status(row), "name": row.name, "kind": row.kind,
            "action": row.action, "record": row.record_id, "collection": row.collection,
            "to": row.to if may else "", "subject": row.subject if may else "", "body": row.body if may else "",
            "hidden": not may, "erased": row.erased_at is not None, "invite": bool(row.ics), "reasons": row.reasons,
            "releasable": row.state == AppEmail.HELD and soft,
            "send_at": row.send_at, "created_at": row.created_at, "ended_at": row.ended_at,
            "by": row.actor.email if row.actor else "a visitor" if row.outside else "",
            "released_by": row.released_by.email if row.released_by else ""})
    return out


def test_send(inst: AppInstallation, m: dict, action: str, effect: int, user) -> AppEmail:
    """The message as it reads on made-up data, to the caller's own address and nobody else's."""
    got = samples(inst, m).get((action, effect))
    if got is None:
        raise LookupError("this message has no sample record to be written from")
    no = control.server_off() or control.workspace_off(inst.workspace_id)
    if no:
        raise outbox.NotNow(no.text)
    if not got["subject"] or not got["body"]:
        raise outbox.NotNow("this message has no words of its own: the person writes them")
    e = m["actions"][action]["effects"][effect]
    to = user.email.strip().lower()
    return AppEmail.objects.create(
        kind=AppEmail.TEST, installation=inst, app=control.app_of(inst), action=action, effect=effect, to=to, to_hash=control.to_hash(to),
        name=(e.get("name") or m["actions"][action]["label"])[:120], subject=got["subject"][:300], body=got["body"],
        why="you asked for this test", actor=user, send_at=timezone.now())
