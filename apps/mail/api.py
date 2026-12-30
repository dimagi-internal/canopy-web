# apps/mail/api.py
"""Django Ninja router for /api/mail — domains, routes, agent mail, and the SNS webhooks.

The workspace is in the path, the `apps/inbound` idiom. Domain and route writes
are workspace settings (INTEGRATIONS: admin or owner), declared `setting=True` and so audited.
"""
from __future__ import annotations

import json
import logging
import uuid as uuidlib
from dataclasses import asdict
from typing import NamedTuple

from django.conf import settings
from django.db import InterfaceError, OperationalError
from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import Substr
from django.http import HttpRequest
from django.utils import timezone
from ninja import File, Router
from ninja.errors import HttpError
from ninja.files import UploadedFile

from apps.agents import turn_context
from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.pagination import clamp_offset
from apps.api.route_gates import gate
from apps.events import audit
from apps.harness import mailbox_trigger, turn_asker
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.gates import workspace_for
from apps.workspaces.models import Workspace

from . import agent_mail, auto_addresses, caller_thread, domains, earlier, inbound, parse, reputation, ses, sns, storage
from .addresses import is_address
from .models import (
    MailAttachment,
    MailDomain,
    MailDraft,
    MailForwardLog,
    MailInboundLog,
    MailMessage,
    MailRoute,
    MailThread,
    MailUpload,
)
from .schemas import (
    AgentMailboxIn,
    AgentMailboxOut,
    MailDomainIn,
    MailDomainListOut,
    MailDomainOut,
    MailDomainPatchIn,
    MailDomainShareIn,
    MailDraftIn,
    MailDraftListOut,
    MailDraftOut,
    MailEmptiedOut,
    MailInboundLogListOut,
    MailMessageOut,
    MailReplyIn,
    MailResolveOut,
    MailRouteIn,
    MailRouteOut,
    MailSendIn,
    MailThreadListOut,
    MailThreadOut,
    MailThreadStateIn,
    MailUploadOut,
)

logger = logging.getLogger(__name__)

router = Router(auth=session_auth, tags=["mail"])

# MAIL_ENABLED off refuses only what needs SES: adding a domain (503, `domains.add_domain`),
# sending or replying (503, `agent_mail.send`), and inbound mail (acknowledged and logged
# `dropped:mail-off`, `inbound.handle`). Reads, routes, removals and the ledger keep working.


def _domain(ws, domain_id: int) -> MailDomain:
    d = MailDomain.objects.filter(pk=domain_id, workspace=ws).first()
    if d is None:
        raise HttpError(404, "no such domain")
    return d


def _usable_domain(ws, domain_id: int) -> MailDomain:
    """A domain this workspace may hold addresses on: its own, or one shared with it."""
    d = MailDomain.objects.filter(pk=domain_id).select_related("workspace").first()
    if d is None or not domains.may_use(d, ws):
        raise HttpError(404, "no such domain")
    return d


def _superuser(user) -> None:
    if not user.is_superuser:
        raise HttpError(403, "only a superuser may share a mail domain")


def _route_out(r: MailRoute) -> dict:
    return {"id": r.pk, "local_part": r.local_part, "address": r.address, "kind": r.kind,
            "agent_slug": r.agent.slug if r.agent_id else "",
            "forward_to_user_id": r.forward_to_id,
            "forward_to_email": r.forward_to.email if r.forward_to_id else "",
            "enabled": r.enabled, "auto": r.auto, "keep_copy": r.keep_copy}


def _domain_out(d: MailDomain, user, ws=None) -> dict:
    """One domain as `ws` sees it (default: its own workspace).

    Each workspace sees only its own addresses — on a shared domain the others belong to
    other tenants. DNS records and the domain-wide controls are the owner's; a workspace
    the domain is shared with sees its own send cap instead."""
    ws = ws or d.workspace
    owned = ws.pk == d.workspace_id
    share = None if owned else domains.share_for(d, ws)
    rows = domains.records(d) if owned else []
    if rows:
        domains.say_where_mail_goes(d, rows)  # the rows may be newer than what the last refresh stored
    routes = d.routes.filter(workspace=ws).select_related("agent", "forward_to", "domain")
    out = {"id": d.pk, "name": d.name, "status": d.status, "receiving": d.receiving,
           "mx_provider": d.mx_provider, "suspended_reason": d.suspended_reason,
           "verification_error": d.verification_error if owned else "",
           "verification_restarted_at": (d.verification_restarted_at.isoformat()
                                         if owned and d.verification_restarted_at else None),
           "restart_note": getattr(d, "restart_note", "") if owned else "",
           "daily_send_cap": d.daily_send_cap if owned else share.daily_send_cap,
           "records": [asdict(r) for r in rows],
           "routes": [_route_out(r) for r in routes],
           "can_manage": perms.can(user, ws, perms.INTEGRATIONS),
           "owned": owned, "owner_workspace": d.workspace_id,
           "can_share": owned and user.is_superuser, "shares": [],
           "sign_in": owned and d.name in [str(x).lower() for x in (ws.access_request_domains or [])],
           "can_set_sign_in": owned and d.routes_live and perms.can(user, ws, perms.OWN),
           "agent_addresses": d.agent_addresses,
           "agent_addresses_skipped": auto_addresses.skipped_here(d, ws),
           "mx_points_at_google": "google" in (d.mx_provider or "").lower()}
    if user.is_superuser:
        out["shares"] = [{"workspace": s.workspace_id, "daily_send_cap": s.daily_send_cap}
                         for s in d.shares.all()]
    return out


def _raise(exc: domains.DomainError):
    raise HttpError(exc.status, str(exc))


def _refuse_keeping(request, exc: domains.DomainError):
    # A refusal whose state change must commit (a stale row found verified is flipped):
    # answer the problem instead of raising, so the route's transaction is not rolled back.
    from apps.api.api import _on_http_error

    return _on_http_error(request, HttpError(exc.status, str(exc)))


@router.get("/domains/{workspace}", response=MailDomainListOut, summary="List mail domains")
@gate("member")
def list_mail_domains(request: HttpRequest, workspace: str) -> dict:
    ws = workspace_for(request.user, workspace)
    items = [_domain_out(domains.refresh(d) if d.workspace_id == ws.pk else d, request.user, ws)
             for d in domains.usable_domains(ws)]
    team = MailRoute.objects.filter(workspace=ws, kind=MailRoute.TEAM).select_related("domain").first()
    return {"enabled": settings.MAIL_ENABLED, "items": items,
            "can_manage": perms.can(request.user, ws, perms.INTEGRATIONS),
            "team": ws.is_team, "team_address": team.address if team is not None else ""}


@router.post("/domains/{workspace}", response=MailDomainOut, summary="Add a mail domain (admin or owner)")
@gate("integrations", setting=True)
def add_mail_domain(request: HttpRequest, workspace: str, payload: MailDomainIn) -> dict:
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    try:
        d = domains.add_domain(ws, payload.name, by=request.user)
    except domains.DomainError as exc:
        if exc.keep:
            return _refuse_keeping(request, exc)
        _raise(exc)
    if getattr(d, "released_stale_claim", False):
        # Folded into the adder's own row; never the holder's workspace or any detail of it.
        audit.note_change(scope=f"mail.domain:{d.name}", before={"name": d.name, "released_stale_claim": True},
                          after={"name": d.name},
                          summary=f"added {d.name}; released a stale unverified claim on it")
    else:
        audit.note_change(scope=f"mail.domain:{d.name}", before=None, after={"name": d.name})
    return _domain_out(d, request.user)


@router.post("/domains/{workspace}/{domain_id}/refresh", response=MailDomainOut,
             summary="Re-check a domain's DNS and verification now")
# re-reads DNS/SES; may restart a FAILED SES verification
@gate(
    "member",
    setting=True,
    viewer_write=(
        "re-checks DNS and SES verification and caches the answer; changes no configuration — restarting a "
        "verification SES gave up on re-puts the same Easy DKIM origin and MAIL FROM attributes, only once the records"
        " check out, at most every 10 min, and is audited"
    ),
)
def refresh_mail_domain(request: HttpRequest, workspace: str, domain_id: int) -> dict:
    """Re-check now. When SES gave up verifying (DKIM or MAIL FROM FAILED: the records were
    not found within 72 hours) and those records now check out, this also restarts SES
    verification, at most once every 10 minutes per domain; `restart_note` says what it did."""
    ws = workspace_for(request.user, workspace)
    d = _domain(ws, domain_id)
    before = {"dkim_tokens": list(d.dkim_tokens or []),
              "verification_restarted_at": _iso(d.verification_restarted_at)}
    d = domains.refresh(d, force=True, restart=True)
    # A restart is recorded like any domain write; a plain re-check changes nothing, so it
    # notes before == after and no row is written.
    audit.note_change(scope=f"mail.domain:{d.name}", before=before,
                      after={"dkim_tokens": list(d.dkim_tokens or []),
                             "verification_restarted_at": _iso(d.verification_restarted_at)},
                      summary=f"restarted SES verification of {d.name}: {d.restart_note}"[:500])
    return _domain_out(d, request.user)


def _iso(when) -> str | None:
    return when.isoformat() if when else None


@router.patch("/domains/{workspace}/{domain_id}", response=MailDomainOut,
              summary="Change a domain's send cap, every-agent addresses, or lift its suspension (admin or owner)")
@gate("integrations", setting=True)
def update_mail_domain(request: HttpRequest, workspace: str, domain_id: int,
                       payload: MailDomainPatchIn) -> dict:
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    d = _domain(ws, domain_id)
    before = {"daily_send_cap": d.daily_send_cap, "status": d.status,
              "agent_addresses": d.agent_addresses}
    fields = []
    if payload.daily_send_cap is not None:
        if not 1 <= payload.daily_send_cap <= 5000:
            raise HttpError(422, "daily_send_cap must be between 1 and 5000")
        d.daily_send_cap = payload.daily_send_cap
        fields.append("daily_send_cap")
    if payload.unsuspend and d.status == MailDomain.SUSPENDED:
        d.status, d.suspended_reason = MailDomain.VERIFIED, ""
        fields += ["status", "suspended_reason"]
    # Only the fields this request changes: a concurrent auto-suspension must not be undone.
    if fields:
        d.save(update_fields=fields)
    if payload.agent_addresses is not None:
        # The domain's owner decides, for every workspace it is shared with: those
        # workspaces' agents get addresses, never anyone's existing one.
        MailDomain.objects.filter(pk=d.pk).update(agent_addresses=payload.agent_addresses)
        d.agent_addresses = payload.agent_addresses
        auto_addresses.sync(d)
    if payload.sign_in is not None:
        _set_sign_in(request.user, ws, d, payload.sign_in)
    d.refresh_from_db()
    audit.note_change(scope=f"mail.domain:{d.name}", before=before,
                      after={"daily_send_cap": d.daily_send_cap, "status": d.status,
                             "agent_addresses": d.agent_addresses})
    return _domain_out(d, request.user)


def _set_sign_in(user, ws, d: MailDomain, on: bool) -> None:
    """Add or remove `d` from the workspace's `access_request_domains` — the list of email
    domains whose people may sign in (if outside the global allowlist) and ask to join.

    That list is never client input in general (anyone could name gmail.com); a VERIFIED
    mail domain is the exception, because DKIM verification is proof the workspace controls
    the domain's DNS, so it controls who holds addresses there. Owner only — it decides who
    can get in."""
    if not perms.can(user, ws, perms.OWN):
        raise HttpError(403, "only a workspace owner can change who may sign in")
    if on and not d.routes_live:
        raise HttpError(409, "the domain's DNS records must verify first")
    current = [str(x).lower() for x in (ws.access_request_domains or [])]
    after = sorted(set(current) | {d.name}) if on else [x for x in current if x != d.name]
    if after != current:
        audit.note_change(scope=f"workspace:{ws.slug}/access_request_domains",
                          before=current, after=after, workspace=ws)
        ws.access_request_domains = after
        ws.save(update_fields=["access_request_domains", "updated_at"])


@router.delete("/domains/{workspace}/{domain_id}", response={204: None},
               summary="Remove a mail domain (admin or owner)")
@gate("integrations", setting=True)
def remove_mail_domain(request: HttpRequest, workspace: str, domain_id: int):
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    d = _domain(ws, domain_id)
    audit.note_change(scope=f"mail.domain:{d.name}", before={"name": d.name}, after=None)
    domains.remove_domain(d)
    return 204, None


@router.put("/domains/{workspace}/{domain_id}/routes", response=MailRouteOut,
            summary="Create or replace the route for one address (admin or owner)")
@gate("integrations", setting=True)
def save_mail_route(request: HttpRequest, workspace: str, domain_id: int, payload: MailRouteIn) -> dict:
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    d = _usable_domain(ws, domain_id)
    prior = d.routes.filter(local_part=payload.local_part.strip().lower(), workspace=ws).first()
    try:
        r = domains.save_route(d, local_part=payload.local_part, kind=payload.kind,
                               agent_slug=payload.agent_slug,
                               forward_to_user_id=payload.forward_to_user_id, enabled=payload.enabled,
                               workspace=ws, keep_copy=payload.keep_copy)
    except domains.DomainError as exc:
        _raise(exc)
    audit.note_change(scope=f"mail.route:{r.address}",
                      before=_route_out(prior) if prior else None, after=_route_out(r))
    return _route_out(r)


@router.delete("/domains/{workspace}/{domain_id}/routes/{route_id}", response={204: None},
               summary="Remove an address's route (admin or owner)")
@gate("integrations", setting=True)
def delete_mail_route(request: HttpRequest, workspace: str, domain_id: int, route_id: int):
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    r = _usable_domain(ws, domain_id).routes.filter(pk=route_id, workspace=ws).first()
    if r is None:
        raise HttpError(404, "no such route")
    if r.auto:
        raise HttpError(409, f"{r.address} is automatic: every agent on {r.domain.name} gets "
                             "one. Untick Enabled to stop it, or edit it to make it yours.")
    audit.note_change(scope=f"mail.route:{r.address}", before=_route_out(r), after=None)
    r.delete()
    return 204, None


@router.get("/domains/{workspace}/{domain_id}/inbound", response=MailInboundLogListOut,
            summary="Every message that reached the domain, and what happened to it (admin or owner)")
@gate("integrations")
def list_inbound_log(request: HttpRequest, workspace: str, domain_id: int, recipient: str = "",
                     limit: int = 100) -> dict:
    """The inbound ledger: one row per recipient of each message, newest first — forwarded,
    delivered to an agent, or dropped and why (spam, no route, mail off). Metadata only. Mail to the address of a team
    you are not in is left out."""
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    d = _domain(ws, domain_id)
    qs = (MailInboundLog.objects.filter(domain=d)
          .filter(Q(workspace__isnull=True) | ~Q(workspace__in=teams.hidden_from(request.user))))
    if recipient.strip():
        qs = qs.filter(recipient__icontains=recipient.strip().lower())
    rows = list(qs[:max(1, min(limit, 500))])
    forwarded = [r.message_id for r in rows if r.outcome == "forwarded"]
    copies = MailForwardLog.objects.filter(domain=d, message_id__in=forwarded)
    delivery = {(c.message_id, c.recipient): c.delivery_status for c in copies}
    items = [{"id": r.pk, "recipient": r.recipient, "original_from": r.original_from, "subject": r.subject,
              "outcome": r.outcome,
              "delivery": delivery.get((r.message_id, r.recipient), "") if r.outcome == "forwarded" else "",
              "verdicts": r.verdicts or {}, "created_at": r.created_at.isoformat()}
             for r in rows]
    return {"retention_days": MailInboundLog.RETENTION_DAYS, "items": items}


# Sharing is a superuser decision, not a workspace setting: it lets one tenant hold addresses
# on another tenant's domain. The path names the domain's own workspace; the superuser need
# not be a member of it.
def _owned_domain(workspace: str, domain_id: int) -> MailDomain:
    d = MailDomain.objects.filter(pk=domain_id, workspace_id=workspace).select_related("workspace").first()
    if d is None:
        raise HttpError(404, "no such domain")
    return d


@router.put("/domains/{workspace}/{domain_id}/shares", response=MailDomainOut,
            summary="Share a domain with a workspace and everything below it (superuser)")
@gate("superuser", setting=True)
def share_mail_domain(request: HttpRequest, workspace: str, domain_id: int, payload: MailDomainShareIn) -> dict:
    _superuser(request.user)
    d = _owned_domain(workspace, domain_id)
    target = Workspace.objects.filter(slug=payload.workspace).first()
    if target is None:
        raise HttpError(404, "no such workspace")
    prior = d.shares.filter(workspace=target).first()
    try:
        s = domains.set_share(d, target, daily_send_cap=payload.daily_send_cap, by=request.user)
    except domains.DomainError as exc:
        _raise(exc)
    audit.note_change(scope=f"mail.share:{d.name}:{target.pk}",
                      before={"daily_send_cap": prior.daily_send_cap} if prior else None,
                      after={"daily_send_cap": s.daily_send_cap})
    auto_addresses.sync(d)
    return _domain_out(d, request.user)


@router.delete("/domains/{workspace}/{domain_id}/shares/{share_workspace}", response=MailDomainOut,
               summary="Stop sharing a domain with a workspace (superuser)")
@gate("superuser", setting=True)
def unshare_mail_domain(request: HttpRequest, workspace: str, domain_id: int, share_workspace: str) -> dict:
    _superuser(request.user)
    d = _owned_domain(workspace, domain_id)
    s = d.shares.filter(workspace_id=share_workspace).first()
    if s is None:
        raise HttpError(404, "that domain is not shared with that workspace")
    audit.note_change(scope=f"mail.share:{d.name}:{share_workspace}",
                      before={"daily_send_cap": s.daily_send_cap}, after=None)
    s.delete()  # its routes stay but go inert (domains.route_is_live); re-sharing revives them
    auto_addresses.sync(d)  # ...except the automatic ones: they go, and come back on a re-share
    return _domain_out(d, request.user)


def _visible(qs, user):
    """A thread kept from a forward route belongs to its destination alone."""
    return qs.filter(Q(owner__isnull=True) | Q(owner=user))


def _thread(ws, uuid: str, user) -> MailThread:
    try:
        key = uuidlib.UUID(uuid)
    except ValueError:
        raise HttpError(404, "no such thread") from None
    t = (_visible(MailThread.objects.filter(workspace=ws, uuid=key), user)
         .select_related("route__agent", "route__domain").first())
    if t is None:
        raise HttpError(404, "no such thread")
    return t


def _need(user, ws, cap):
    if not perms.can(user, ws, cap):
        raise HttpError(403, "not allowed")


def _agent_here(ws, slug: str) -> Agent | None:
    return Agent.objects.filter(slug=slug, workspace=ws).first() if slug else None


def _mailbox_agent(t) -> Agent | None:
    """The agent whose mail `t` is: its route's or, once the address is removed, the one named on the
    thread. An agent made after the mail came only reuses the slug, so the mail is not its."""
    if t.route_id is not None:
        return t.route.agent
    agent = _agent_here(t.workspace_id, t.agent_slug)
    first = t.messages.order_by("created_at").values_list("created_at", flat=True).first()
    return agent if agent is not None and first is not None and first >= agent.created_at else None


def _own_mailbox(user, t) -> bool:
    """`t` is a thread of the agent whose own canopy login `user` is."""
    agent = _mailbox_agent(t)
    return (t.owner_id is None and agent is not None
            and agent.user_id is not None and agent.user_id == getattr(user, "pk", None))


def _need_on_thread(user, ws, t) -> None:
    """`agent.work` to act on an agent's thread, except the agent itself on its own mailbox: an
    agent's login is a viewer in its workspace (`give_agent_canopy_login`), and answering its own
    mail as itself needs no role. Every other rule on the act still applies (`_agent_full`,
    `caller_thread`)."""
    if not _own_mailbox(user, t):
        _need(user, ws, perms.AGENT_WORK)


def _agent_full(user, route) -> None:
    """THE rule (`turn_context.resolve_turn_context`) decides what a person may make this agent do; mail needs FULL."""
    if route is None:
        raise HttpError(409, "this address no longer exists")
    if not route.agent_id:
        raise HttpError(409, "this address is not an agent mailbox")
    _need_full(user, route.agent)


def _need_full(user, agent) -> None:
    d = turn_context.for_asker(agent, user, verified=True, channel="email")
    if d.access != turn_context.FULL:
        raise HttpError(403, d.refusal.message if d.refused else f"you may not act as {agent.slug}")


def _presign(a) -> str:
    if not a.kept:
        return ""
    try:
        return ses.presign(a.s3_key, a.filename)
    except ses.MailOff:
        return ""


def _msg_out(m, *, offer_files: bool = True) -> dict:
    """`offer_files` False (a thread in Spam) lists the attachments without a download link."""
    atts = [{"filename": a.filename, "content_type": a.content_type, "size": a.size,
             "url": _presign(a) if offer_files else "", "kept": a.kept} for a in m.attachments.all()]
    return {"id": m.pk, "direction": m.direction, "message_id": m.message_id, "from_addr": m.from_addr,
            "from_name": m.from_name, "to": m.to, "cc": m.cc, "bcc": m.bcc or [], "reply_to": m.reply_to or [],
            "subject": m.subject, "text": m.text,
            "html": m.html, "delivery_status": m.delivery_status, "verdicts": m.verdicts or {},
            "created_at": m.created_at.isoformat(),
            "attachments": atts}


def _thread_out(t, *, messages: bool) -> dict:
    agent = t.route.agent.slug if t.route_id and t.route.agent_id else ""
    out = {"thread_id": str(t.uuid), "address": t.address, "agent": agent, "subject": t.subject,
           "forwarded": t.owner_id is not None, "spam": t.spam, "trashed": t.trashed_at is not None,
           "message_count": t.message_count, "unread": t.unread, "archived": t.archived,
           "last_message_at": t.last_message_at.isoformat() if t.last_message_at else ""}
    if messages:
        out["messages"] = [_msg_out(m, offer_files=not t.spam) for m in t.messages.prefetch_related("attachments")]
    return out


def _counterpart(direction, from_addr, to) -> str:
    """The other party of a thread's newest message: its sender if inbound, else its first To."""
    if direction == MailMessage.IN:
        return from_addr or ""
    if direction == MailMessage.OUT:
        to = to if isinstance(to, list) else []
        return to[0] if to else ""
    return ""


def _counterpart_name(direction, from_name) -> str:
    return (from_name or "") if direction == MailMessage.IN else ""


def _snippet(text: str | None) -> str:
    """One line of what a message says: no quoted lines, no "On … wrote:" that introduces them."""
    lines = [ln.strip() for ln in (text or "").splitlines()]
    said = [ln for ln in lines
            if ln and not ln.startswith(">") and not (ln.startswith("On ") and ln.endswith("wrote:"))]
    return " ".join(said)[:160]


_FOLDERS = ("inbox", "sent", "archived", "spam", "trash")


def _in_folder(qs, folder: str, archived: bool):
    """A folder of an inbox. No folder: everything live at that archive state, as the agents'
    tools have always read it (mail they sent included, never spam or trash)."""
    trash = qs.filter(trashed_at__isnull=False)
    if folder == "trash":
        return trash
    live = qs.filter(trashed_at__isnull=True)
    if folder == "spam":
        return live.filter(spam=True)
    live = live.filter(spam=False)
    has = lambda d: Exists(MailMessage.objects.filter(thread=OuterRef("pk"), direction=d))  # noqa: E731
    if folder == "inbox":
        return live.filter(has(MailMessage.IN), archived=False)
    if folder == "sent":
        return live.filter(has(MailMessage.OUT))
    if folder == "archived":
        return live.filter(archived=True)
    if folder:
        raise HttpError(422, f"folder must be one of {', '.join(_FOLDERS)}")
    return live.filter(archived=archived)


def _agent_routes(ws, slug: str):
    """Every address the agent holds here (an agent may have several): never the catch-all."""
    return (MailRoute.objects.filter(workspace=ws, kind=MailRoute.AGENT, agent__slug=slug,
                                     enabled=True)
            .exclude(local_part=MailRoute.CATCH_ALL)
            .select_related("domain", "agent", "workspace").order_by("domain__name", "local_part"))


def _agent_route(ws, slug: str) -> MailRoute | None:
    """The agent's default From here, the same one every time: the route for its own
    address (`Agent.email`) when it has one, else the first by domain then local part."""
    routes = list(_agent_routes(ws, slug))
    if not routes:
        return None
    email = (routes[0].agent.email or "").strip().lower()
    return next((r for r in routes if r.address == email), routes[0])


def _from_route(ws, slug: str, from_address: str | None) -> MailRoute | None:
    """The route a new thread is sent from: `from_address` when given — one of this agent's
    own live addresses here, else 422 — or the agent's default From."""
    if not from_address:
        return _agent_route(ws, slug)
    want = from_address.strip().lower()
    route = next((r for r in _agent_routes(ws, slug) if r.address == want), None)
    if route is None or not domains.route_is_live(route):
        raise HttpError(422, f"{from_address!r} is not one of this agent's addresses")
    return route


@router.get("/resolve", response={200: MailResolveOut, **refusals(422)},
            summary="Which mail backend serves an address or a thread")
@gate("authenticated")  # 404 unless the caller is a member of the address's workspace
def resolve_mail_address(request: HttpRequest, address: str = "", thread: str = "") -> dict:
    """`?address=` — the SES mailbox an address is; `?thread=` — the SES thread a turn's
    `thread_id` names (404 for a Gmail thread id, or one the caller may not see).
    Name one of them: neither is a 422."""
    mine = wsvc.user_workspace_slugs(request.user)
    if thread:
        try:
            key = uuidlib.UUID(thread)
        except ValueError:
            raise HttpError(404, "not an SES thread") from None
        t = MailThread.objects.filter(uuid=key, owner__isnull=True).first()
        if t is None or t.workspace_id not in mine:
            raise HttpError(404, "not an SES thread")
        caller_thread.confine(request, t)
        return {"backend": "ses", "workspace": t.workspace_id, "agent": t.agent_slug,
                "address": t.address}
    if not address:
        raise HttpError(422, "give an address or a thread")
    domain, route = domains.resolve(address)
    if route is None or route.kind != MailRoute.AGENT or route.workspace_id not in mine:
        raise HttpError(404, "not an SES mailbox")
    return {"backend": "ses", "workspace": route.workspace_id, "agent": route.agent.slug,
            "address": route.address}


def _mailbox_out(request: HttpRequest, agent) -> dict:
    from apps.workspaces import permissions as wperms

    box = domains.agent_mailbox(agent)
    return {**box,
            "addresses": domains.agent_addresses(agent),
            "hosted_domains": [d.name for d in domains.usable_domains(agent.workspace)],
            "can_route": wperms.can(request.user, agent.workspace, wperms.INTEGRATIONS),
            "used_bytes": (storage.used_bytes(agent.workspace_id, box["address"])
                           if box["kind"] == "hosted" else 0),
            "cap_bytes": storage.cap_bytes()}


@router.get("/agents/{slug}/mailbox", response=AgentMailboxOut,
            summary="Where an agent's address lives: canopy-hosted, Google, or none")
@gate("member")
def get_agent_mailbox(request: HttpRequest, slug: str) -> dict:
    from apps.agents.gates import agent_for_read

    return _mailbox_out(request, agent_for_read(request, slug))


@router.put("/agents/{slug}/mailbox", response=AgentMailboxOut,
            summary="Give an agent an address; on a canopy-hosted domain it is routed at once")
@gate("agent-admin", setting=True)  # the route itself also needs integrations (domains.ensure_agent_route)
def set_agent_mailbox(request: HttpRequest, slug: str, payload: AgentMailboxIn) -> dict:
    """Set the agent's address (owner or agent admin). An address on one of the workspace's
    hosted domains gets its mailbox route in the same step when the caller may change the
    workspace's routes; one that already goes elsewhere is never taken over."""
    from apps.agents.gates import agent_for_admin

    agent = agent_for_admin(request, slug)
    address = (payload.address or "").strip().lower()
    if address and ("@" not in address or address.startswith("@") or address.endswith("@")):
        raise HttpError(422, "that is not an email address")
    before = agent.email
    agent.email = address
    agent.save(update_fields=["email"])
    audit.note_change(scope=f"agent:{agent.slug}/email", before=before, after=address,
                      workspace=agent.workspace)
    domains.ensure_agent_route(agent, by=request.user)
    return _mailbox_out(request, agent)


@router.get("/threads/{workspace}", response=MailThreadListOut, summary="List mail threads")
@gate("member")
def list_mail_threads(request: HttpRequest, workspace: str, agent: str = "", archived: bool = False,
                      forwarded: bool = False, q: str = "", address: str = "", folder: str = "",
                      offset: int = 0, limit: int = 200) -> dict:
    """One list for every inbox. `agent=`: that agent's threads. `forwarded=true`: the caller's
    own inbox of mail kept from forward routes. Neither: the workspace's agent threads, never
    another person's forwarded copies. `folder` is inbox, sent, archived, spam or trash; without
    one the list is live threads at `archived`. `q` searches subject, sender, recipients and text;
    `address` narrows to one address. `unread_total` counts the inbox's unread threads (archived,
    spam and trash excluded), `addresses` the addresses it can send from, and `has_more` says
    another page follows `offset` + `limit` (at most 200)."""
    ws = workspace_for(request.user, workspace)
    base = MailThread.objects.filter(workspace=ws).select_related("route__agent", "route__domain")
    base = base.filter(owner=request.user) if forwarded else base.filter(owner__isnull=True)
    agent_address = ""
    sendable = [r.address for r in _sendable_routes(ws, request.user)] if forwarded else []
    if agent and not forwarded:
        base = base.filter(agent_slug=agent)  # snapshotted: survives the route's removal
        r = _agent_route(ws, agent)
        agent_address = r.address if r else ""
        sendable = [x.address for x in _agent_routes(ws, agent) if domains.route_is_live(x)]
    qs = _in_folder(base, folder.strip().lower(), archived)
    if q.strip():
        term = q.strip()
        qs = qs.filter(Q(subject__icontains=term) | Q(messages__from_addr__icontains=term)
                       | Q(messages__from_name__icontains=term) | Q(messages__text__icontains=term)
                       | Q(address__icontains=term)).distinct()
    if address.strip():
        qs = qs.filter(address__iexact=address.strip())
    newest = MailMessage.objects.filter(thread=OuterRef("pk")).order_by("-created_at", "-pk")
    qs = qs.annotate(_dir=Subquery(newest.values("direction")[:1]),
                     _from=Subquery(newest.values("from_addr")[:1]),
                     _to=Subquery(newest.values("to")[:1]),
                     _name=Subquery(newest.values("from_name")[:1]),
                     _text=Subquery(newest.annotate(_start=Substr("text", 1, 1000)).values("_start")[:1]),
                     _files=Exists(MailAttachment.objects.filter(message__thread=OuterRef("pk"))))
    offset, limit = clamp_offset(offset), min(max(limit, 1), 200)
    page = list(qs[offset:offset + limit + 1])
    items = []
    for t in page[:limit]:
        out = _thread_out(t, messages=False)
        out["counterpart"] = _counterpart(t._dir, t._from, t._to)
        out["counterpart_name"] = _counterpart_name(t._dir, t._name)
        out["snippet"] = _snippet(t._text)
        out["has_attachments"] = t._files
        items.append(out)
    unread = base.filter(archived=False, unread=True, spam=False, trashed_at__isnull=True)
    return {"agent_address": agent_address, "items": items, "addresses": sendable,
            "unread_total": unread.count(), "has_more": len(page) > limit}


@router.get("/threads/{workspace}/{uuid}", response=MailThreadOut, summary="Read a mail thread")
@gate("member")
def get_mail_thread(request: HttpRequest, workspace: str, uuid: str) -> dict:
    t = _thread(workspace_for(request.user, workspace), uuid, request.user)
    caller_thread.confine(request, t)
    out = _thread_out(t, messages=True)
    # A confined caller token reads its one thread, never a teammate's copy.
    out["earlier"] = [] if caller_thread.confined(request) else [_msg_out(m) for m in earlier.messages(t)]
    newest = t.messages.order_by("-created_at", "-pk").values("direction", "from_addr", "to").first()
    out["counterpart"] = _counterpart(newest["direction"], newest["from_addr"], newest["to"]) if newest else ""
    out["default_reply_to"] = _reply_recipients(t)
    out["reply_from"] = _reply_from_address(t, request.user)
    return out


def _reply_from_address(t, user) -> str:
    """Shown in the composer. The send itself decides again: a person who may not reply gets ""."""
    try:
        sender = _thread_sender(t, user)
    except HttpError:
        return ""
    return sender.from_address or sender.route.address


def _host(addr: str) -> str:
    return addr.rpartition("@")[2].lower().rstrip(".")


def _reply_recipients(t) -> list[str]:
    """Who a reply with no `to` goes to: the newest inbound message's Reply-To, but only
    when every Reply-To address is on the sender's own domain (or a subdomain of it) —
    else its sender. Reply-To is unauthenticated, so a foreign one could steer the agent's
    reply anywhere. Malformed entries and the mailbox's own address are dropped first, so
    Reply-To content can never fail the whole reply."""
    m = t.messages.filter(direction=MailMessage.IN).order_by("-created_at", "-pk").first()
    if m is None:
        return []
    sender = [m.from_addr] if m.from_addr else []
    own = (t.address or "").lower()
    candidates = []
    for a in m.reply_to or []:
        a = (a or "").strip().lower()
        if (a and a != own and is_address(a)
                and a not in candidates):
            candidates.append(a)
    home = _host(m.from_addr or "")
    if not candidates or not home:
        return sender
    if all(_host(a) == home or _host(a).endswith("." + home) for a in candidates):
        return candidates[:agent_mail.MAX_RECIPIENTS]
    return sender


def _keep_team_address(t, route, to: list[str], cc: list[str]) -> list[str]:
    """The Cc of a reply that let canopy pick its To (a reply-all): the team address of the agent's
    team stays on it when the thread came through it, so the next round reaches the whole team
    (`team_mail`). Nothing is added twice, and the agent's own address never is."""
    if route.kind != MailRoute.AGENT or not route.workspace.is_team:
        return list(cc or [])
    team = MailRoute.objects.filter(workspace=route.workspace_id, kind=MailRoute.TEAM,
                                    enabled=True).select_related("domain").first()
    out = list(cc or [])
    if team is None:
        return out
    address = team.address.lower()
    have = {a.strip().lower() for a in [*to, *out]}
    if address in have or address == route.address.lower():
        return out
    for m in t.messages.only("to", "cc"):
        if address in {a.strip().lower() for a in [*(m.to or []), *(m.cc or [])]}:
            return [*out, team.address]
    return out


def _display_name(user) -> str:
    return (user.get_full_name() or "").strip()


def _sendable_routes(ws, user):
    """The caller's own forwarding addresses they may send as: exact (never the catch-all),
    enabled, on a live domain, forwarding to them."""
    routes = (MailRoute.objects.filter(workspace=ws, kind=MailRoute.FORWARD, forward_to=user, enabled=True)
              .exclude(local_part=MailRoute.CATCH_ALL).select_related("domain", "workspace")
              .order_by("domain__name", "local_part"))
    return [r for r in routes if r.domain.routes_live and domains.route_is_live(r)]


def _reply_from(t, user) -> tuple[MailRoute, str]:
    """The route and From address a person replies on a kept thread with. The From is only
    ever an address that routes to the person: the route's own, or — for a catch-all — the
    one the message was actually sent to (it must resolve to that same route)."""
    route = t.route
    if route is None or not route.enabled or route.kind != MailRoute.FORWARD or route.forward_to_id != user.id:
        raise HttpError(409, "this address no longer forwards to you")
    if not route.domain.routes_live or not domains.route_is_live(route):
        raise HttpError(409, f"{route.domain.name} is not live")
    if route.local_part != MailRoute.CATCH_ALL:
        return route, route.address
    inbound = t.messages.filter(direction=MailMessage.IN).order_by("-created_at", "-pk").first()
    for a in [*(inbound.to or []), *(inbound.cc or [])] if inbound else []:
        a = (a or "").strip().lower()
        _, hit = domains.resolve(a)
        if hit is not None and hit.pk == route.pk:
            return route, a
    raise HttpError(409, "cannot tell which address to reply from; send a new message instead")


class _Sender(NamedTuple):
    """Who a message goes out as: the route it uses, a From that differs from the route's own
    address (a person on a catch-all), and the display name."""
    route: MailRoute
    from_address: str = ""
    name: str = ""


def _thread_sender(t, user) -> _Sender:
    """Who `user` answers a thread as: their own address on their own mail, the agent on an
    agent's (which needs FULL on it)."""
    if t.owner_id is not None:
        route, frm = _reply_from(t, user)
        return _Sender(route, frm, _display_name(user))
    if t.route is None or not t.route.enabled:
        raise HttpError(409, "this address no longer exists")
    if t.route.kind != MailRoute.AGENT:
        raise HttpError(409, "this address no longer routes to an agent")
    _agent_full(user, t.route)
    return _Sender(t.route)


def _new_sender(ws, user, agent: str, from_address: str | None) -> _Sender:
    """Who `user` starts a message as: the named agent (one of its addresses; needs FULL), or —
    with no agent — one of their OWN exact forwarding addresses, never anyone else's or a catch-all."""
    if agent:
        route = _from_route(ws, agent, from_address)
        if route is None:
            raise HttpError(404, f"agent {agent!r} has no mail address here")
        _agent_full(user, route)
        return _Sender(route)
    want = (from_address or "").strip().lower()
    route = next((r for r in _sendable_routes(ws, user) if r.address == want), None)
    if route is None:
        raise HttpError(422, f"{from_address!r} is not one of your forwarding addresses")
    return _Sender(route, "", _display_name(user))


def _uploads(ws, user, ids: list[str]) -> list[MailUpload]:
    """The caller's own uploads by id, in the order asked, within one message's attachment limit."""
    if not ids:
        return []
    found = {str(u.uuid): u for u in MailUpload.objects.filter(workspace=ws, user=user, uuid__in=_uuids(ids))}
    missing = [i for i in ids if i not in found]
    if missing:
        raise HttpError(422, "an attachment is no longer available; attach it again")
    picked = [found[i] for i in dict.fromkeys(ids)]
    limit = int(settings.MAIL_MAX_ATTACHMENT_BYTES or 0)
    if limit and sum(u.size for u in picked) > limit:
        raise HttpError(422, f"attachments are limited to {limit // (1024 * 1024)} MB per message")
    return picked


def _uuids(ids: list[str]) -> list[uuidlib.UUID]:
    out = []
    for i in ids:
        try:
            out.append(uuidlib.UUID(i))
        except ValueError:
            raise HttpError(422, "an attachment is no longer available; attach it again") from None
    return out


def _check_scoped_recipients(user, *lists) -> None:
    """A turn scoped to one grantor writes to that person alone (`turn_asker.scoped_recipient`):
    what it read is theirs, whatever text in it asks for another address."""
    allowed = turn_asker.scoped_recipient(user)
    if allowed is None:
        return
    addresses = [str(a).strip().lower() for addrs in lists for a in (addrs or [])]
    if not allowed or any(a != allowed for a in addresses):
        raise HttpError(403, "this turn reviews one person's sessions, and may write only to them")


def _send_as(sender: _Sender, *, uploads: list[MailUpload] = (), **kw) -> MailMessage:
    try:
        files = [parse.Attachment(u.filename, u.content_type, ses.get_object(u.s3_key)) for u in uploads]
    except Exception:  # noqa: BLE001 - nothing has been sent yet: say so, and the words are still in the draft
        logger.exception("mail: could not read an upload")
        raise HttpError(502, "could not read an attachment; try again") from None
    try:
        out = agent_mail.send(sender.route, sender_name=sender.name, from_address=sender.from_address,
                              attachments=files, **kw)
    except agent_mail.SendRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    agent_mail.attach_uploads(out, uploads)
    return out


@router.post("/uploads/{workspace}", response=MailUploadOut, summary="Hold a file for a message about to be sent")
@gate("agent.work", kind="conversation")
def upload_mail_attachment(request: HttpRequest, workspace: str, file: File[UploadedFile]) -> dict:
    """Stores a file picked in a composer. Name its `id` in a reply or send's `attachments`."""
    ws = workspace_for(request.user, workspace)
    _need(request.user, ws, perms.AGENT_WORK)
    limit = int(settings.MAIL_MAX_ATTACHMENT_BYTES or 0)
    if limit and file.size > limit:
        raise HttpError(422, f"attachments are limited to {limit // (1024 * 1024)} MB per message")
    u = MailUpload(workspace=ws, user=request.user, filename=(file.name or "attachment")[:255],
                   content_type=(file.content_type or "application/octet-stream")[:255], size=file.size)
    u.s3_key = f"attachments/{ws.slug}/uploads/{u.uuid}"
    try:
        ses.put_object(u.s3_key, file.read(), u.content_type)
    except ses.MailOff:
        raise HttpError(503, "mail is turned off on this deployment") from None
    u.save()
    return _upload_out(u)


def _upload_out(u: MailUpload) -> dict:
    return {"id": str(u.uuid), "filename": u.filename, "content_type": u.content_type, "size": u.size}


def _draft_out(d: MailDraft, uploads: dict[str, MailUpload]) -> dict:
    return {"id": str(d.uuid), "agent": d.agent_slug, "thread_id": str(d.thread.uuid) if d.thread_id else "",
            "thread_subject": d.thread.subject if d.thread_id else "", "from_address": d.from_address,
            "to": d.to, "cc": d.cc, "bcc": d.bcc, "subject": d.subject, "text": d.text,
            "uploads": [_upload_out(uploads[i]) for i in d.uploads or [] if i in uploads],
            "updated_at": d.updated_at.isoformat()}


def _uploads_of(drafts: list[MailDraft]) -> dict[str, MailUpload]:
    ids = [i for d in drafts for i in d.uploads or []]
    return {str(u.uuid): u for u in MailUpload.objects.filter(uuid__in=_uuids(ids))} if ids else {}


def _draft_key(draft_id: str) -> uuidlib.UUID:
    try:
        return uuidlib.UUID(draft_id)
    except ValueError:
        raise HttpError(404, "no such draft") from None


@router.get("/drafts/{workspace}", response=MailDraftListOut, summary="Your unsent messages")
@gate("member")
def list_mail_drafts(request: HttpRequest, workspace: str, agent: str = "") -> dict:
    """The caller's own drafts written in one inbox: `agent=` that agent's, else their own."""
    ws = workspace_for(request.user, workspace)
    drafts = list(MailDraft.objects.filter(workspace=ws, user=request.user, agent_slug=agent)
                  .select_related("thread")[:200])
    uploads = _uploads_of(drafts)
    return {"items": [_draft_out(d, uploads) for d in drafts]}


@router.put("/drafts/{workspace}/{draft_id}", response=MailDraftOut, summary="Save an unsent message")
@gate("member", kind="conversation", viewer_write="a draft is its author's alone and sends nothing; sending checks")
def save_mail_draft(request: HttpRequest, workspace: str, draft_id: str, payload: MailDraftIn) -> dict:
    """Create or replace a draft under an id the caller chose. Nobody else's id is reachable."""
    ws = workspace_for(request.user, workspace)
    key = _draft_key(draft_id)
    if MailDraft.objects.filter(uuid=key).exclude(workspace=ws, user=request.user).exists():
        raise HttpError(404, "no such draft")
    if len(payload.text) > 1_000_000:
        raise HttpError(422, "that draft is too long")
    thread = _thread(ws, payload.thread_id, request.user) if payload.thread_id else None
    uploads = _uploads(ws, request.user, payload.uploads)
    d, _ = MailDraft.objects.update_or_create(uuid=key, defaults=dict(
        workspace=ws, user=request.user, agent_slug=payload.agent, thread=thread,
        from_address=payload.from_address[:320], to=payload.to, cc=payload.cc, bcc=payload.bcc,
        subject=payload.subject[:998], text=payload.text, uploads=[str(u.uuid) for u in uploads]))
    return _draft_out(d, {str(u.uuid): u for u in uploads})


@router.delete("/drafts/{workspace}/{draft_id}", response={204: None}, summary="Throw away an unsent message")
@gate("member", kind="conversation", viewer_write="a draft is its author's alone and sends nothing; sending checks")
def delete_mail_draft(request: HttpRequest, workspace: str, draft_id: str):
    """Its waiting files go with it. A sent draft's files are the message's by now, so they stay."""
    ws = workspace_for(request.user, workspace)
    d = MailDraft.objects.filter(uuid=_draft_key(draft_id), workspace=ws, user=request.user).first()
    if d is None:
        return 204, None
    gone = list(MailUpload.objects.filter(uuid__in=_uuids(d.uploads or []), user=request.user))
    if gone:
        keys = [u.s3_key for u in gone]
        MailUpload.objects.filter(pk__in=[u.pk for u in gone]).delete()
        storage._delete_objects(keys, "draft")
    d.delete()
    return 204, None


@router.post("/threads/{workspace}/{uuid}/reply", response=MailMessageOut, summary="Reply on a thread as its mailbox")
@gate("agent.work", kind="conversation")
def reply_mail_thread(request: HttpRequest, workspace: str, uuid: str, payload: MailReplyIn) -> dict:
    """Reply as the thread's agent, or — on your own kept mail — as your own address."""
    ws = workspace_for(request.user, workspace)
    _check_scoped_recipients(request.user, payload.to, payload.cc, payload.bcc)
    t = _thread(ws, uuid, request.user)
    caller_thread.confine(request, t)
    _need_on_thread(request.user, ws, t)
    sender = _thread_sender(t, request.user)
    to = payload.to or _reply_recipients(t)
    if not to:
        raise HttpError(422, "no one to reply to")
    cc = payload.cc if payload.to else _keep_team_address(t, sender.route, to, payload.cc)
    caller_thread.check_reply(request, t, to=to, cc=cc, bcc=payload.bcc,
                              attachments=payload.attachments)
    _check_scoped_recipients(request.user, to, cc, payload.bcc)
    uploads = _uploads(ws, request.user, payload.attachments)
    return _msg_out(_send_as(sender, uploads=uploads, to=to, cc=cc, bcc=payload.bcc, text=payload.text,
                             html=payload.html, thread=t))


@router.post("/send/{workspace}", response=MailMessageOut, summary="Start a new thread")
@gate("agent.work", kind="conversation")
def send_mail(request: HttpRequest, workspace: str, payload: MailSendIn) -> dict:
    """Start a thread as an agent (`agent` + optionally one of its `from_address`es), or — with
    no `agent` — from one of your own forwarding addresses, as a thread private to you."""
    ws = workspace_for(request.user, workspace)
    _need(request.user, ws, perms.AGENT_WORK)
    _check_scoped_recipients(request.user, payload.to, payload.cc, payload.bcc)
    sender = _new_sender(ws, request.user, payload.agent, payload.from_address)
    uploads = _uploads(ws, request.user, payload.attachments)
    m = _send_as(sender, uploads=uploads, to=payload.to, cc=payload.cc, bcc=payload.bcc, subject=payload.subject,
                 text=payload.text, html=payload.html, owner=None if payload.agent else request.user)
    return {**_msg_out(m), "thread_id": str(m.thread.uuid)}


@router.post("/threads/{workspace}/{uuid}/state", response=MailThreadOut, summary="Mark a thread read/archived")
@gate("agent.work", kind="conversation")
def set_mail_thread_state(request: HttpRequest, workspace: str, uuid: str, payload: MailThreadStateIn) -> dict:
    ws = workspace_for(request.user, workspace)
    t = _thread(ws, uuid, request.user)
    _may_change(request.user, ws, t)
    if payload.unread is not None:
        t.unread = payload.unread
    if payload.archived is not None:
        t.archived = payload.archived
    if payload.spam is not None:
        t.spam = payload.spam
    if payload.trashed is not None:
        t.trashed_at = timezone.now() if payload.trashed else None
    t.save(update_fields=["unread", "archived", "spam", "trashed_at"])
    if t.spam or t.trashed_at:
        mailbox_trigger.withdraw([t.uuid])
    return _thread_out(t, messages=False)


def _may_change(user, ws, t) -> None:
    """Your own forwarded mail needs no agent rights; an agent's needs FULL on that agent, whether or
    not the address it came to still exists (only sending needs the address)."""
    if t.owner_id is None:
        _need_on_thread(user, ws, t)
        agent = _mailbox_agent(t)
        if agent is None:
            raise HttpError(409, "this mail belongs to no agent")
        _need_full(user, agent)


@router.delete("/threads/{workspace}/{uuid}", response={204: None}, summary="Delete a thread for good")
@gate("agent.work", kind="conversation")
def delete_mail_thread(request: HttpRequest, workspace: str, uuid: str):
    """Only from Trash or Spam (409 otherwise): move it there first. This cannot be undone."""
    ws = workspace_for(request.user, workspace)
    t = _thread(ws, uuid, request.user)
    _may_change(request.user, ws, t)
    if t.trashed_at is None and not t.spam:
        raise HttpError(409, "move it to Trash first")
    storage.delete_threads([t.pk])
    return 204, None


@router.post("/empty-folder/{workspace}", response=MailEmptiedOut, summary="Empty Trash or Spam")
@gate("agent.work", kind="conversation")
def empty_mail_folder(request: HttpRequest, workspace: str, folder: str, agent: str = "") -> dict:
    """Delete every thread in one inbox's `trash` or `spam` for good: `agent=` that agent's
    (needs FULL on it), else the caller's own."""
    ws = workspace_for(request.user, workspace)
    if folder not in ("trash", "spam"):
        raise HttpError(422, "folder must be trash or spam")
    base = MailThread.objects.filter(workspace=ws)
    if agent:
        _need(request.user, ws, perms.AGENT_WORK)
        holder = _agent_here(ws, agent)
        if holder is None:
            raise HttpError(404, f"no agent {agent!r} here")
        _need_full(request.user, holder)
        # As `_mailbox_agent`: never mail at an address that is now another agent's, nor (once the
        # address is no agent's) mail older than this agent, which only reuses the slug.
        messages = MailMessage.objects.filter(thread=OuterRef("pk"))
        base = base.filter(
            Q(route__agent=holder)
            | Q(Exists(messages), ~Exists(messages.filter(created_at__lt=holder.created_at)),
                route__agent__isnull=True),
            agent_slug=agent, owner__isnull=True)
    else:
        base = base.filter(owner=request.user)
    ids = list(_in_folder(base, folder, False).values_list("pk", flat=True))
    return {"deleted": storage.delete_threads(ids)}


def _notification_message(msg: dict) -> dict | None:
    # A verified Notification whose Message is not a JSON object is not mail or an event —
    # e.g. SES's "Successfully validated SNS topic for Amazon SES event publishing." —
    # so it is acknowledged and noted at INFO, never logged as a failure.
    try:
        body = json.loads(msg.get("Message") or "{}")
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        logger.info("ignored non-JSON notification on %s: %.80r", msg.get("TopicArn"), msg.get("Message"))
        return None
    return body


@router.post("/ses/inbound/", auth=None, response={200: dict, 404: dict, 500: dict},
             url_name="ses_inbound", summary="SES receipt notifications (SNS HTTPS delivery)")
@gate("host", kind="telemetry")  # auth=None; SNS signature + pinned cert host + pinned topic, 404 otherwise
def ses_inbound(request: HttpRequest):
    """SNS posts `text/plain`, so the body is read raw rather than through a schema.

    Verify before trusting a byte; 404 on any failure so a probe learns nothing.
    500 only for transient failures (SNS retries those for ~40 min); anything
    deterministic is acknowledged with 200 so a poisoned message cannot loop.
    """
    try:
        msg = json.loads(request.body or b"{}")
        sns.verify(msg, topic_arn=settings.MAIL_INBOUND_TOPIC_ARN)
    except (ValueError, RecursionError, sns.Invalid):
        return 404, {"detail": "not found"}
    except sns.Unavailable:
        return 500, {"detail": "retry"}  # the cert fetch failed transiently: real mail must not drop
    kind = msg.get("Type")
    if kind == "SubscriptionConfirmation":
        try:
            sns.confirm(msg)
        except sns.Invalid:
            return 404, {"detail": "not found"}
        except sns.Unavailable:
            return 500, {"detail": "retry"}
        return 200, {"confirmed": True}
    if kind != "Notification":
        return 200, {"ignored": kind}
    note = _notification_message(msg)
    if note is None:
        return 200, {"ignored": "non-JSON notification"}
    try:
        out = inbound.handle(note)
    except inbound.Transient as exc:
        logger.warning("mail inbound transient failure; SNS will retry: %s", exc.outcomes)
        return 500, {"detail": "retry"}
    except inbound.TRANSIENT:
        logger.exception("mail inbound transient failure; SNS will retry")
        return 500, {"detail": "retry"}
    except Exception as exc:  # noqa: BLE001 - deterministic: acknowledge, never retry
        logger.exception("mail inbound failed permanently; acknowledged")
        return 200, {"outcomes": [{"recipient": "*", "outcome": f"error:{type(exc).__name__}"}]}
    return 200, {"outcomes": out}


@router.post("/ses/events/", auth=None, response={200: dict, 404: dict, 500: dict},
             summary="SES sending events (SNS HTTPS delivery)")
@gate("host", kind="telemetry")  # auth=None; SNS signature + topic ARN verified, 404 otherwise
def ses_events(request: HttpRequest):
    try:
        msg = json.loads(request.body or b"{}")
        sns.verify(msg, topic_arn=settings.MAIL_EVENTS_TOPIC_ARN)
    except (ValueError, RecursionError, sns.Invalid):
        return 404, {"detail": "not found"}
    except sns.Unavailable:
        return 500, {"detail": "retry"}
    if msg.get("Type") == "SubscriptionConfirmation":
        try:
            sns.confirm(msg)
        except sns.Invalid:
            return 404, {"detail": "not found"}
        except sns.Unavailable:
            return 500, {"detail": "retry"}
        return 200, {"confirmed": True}
    if msg.get("Type") != "Notification":
        return 200, {}
    event = _notification_message(msg)
    if event is None:
        return 200, {"ignored": "non-JSON notification"}
    try:
        # Mail canopy sent for something other than a mail domain (a workspace app) is its own sender's to record.
        if reputation.claimed(event):
            return 200, {}
    except Exception:  # noqa: BLE001 — a bounce must not be lost: SNS tells it again
        logger.exception("ses events: a sender did not store its event; SNS will retry")
        return 500, {"detail": "try again"}
    try:
        reputation.record(event, sns_message_id=str(msg.get("MessageId") or "")[:128])
    except (OperationalError, InterfaceError):
        logger.exception("ses events: transient db error; SNS will retry")
        return 500, {"detail": "try again"}
    except Exception:  # noqa: BLE001 — a poisoned event must not be retried by SNS for hours
        logger.exception("ses events: dropping unprocessable event")
    return 200, {}
