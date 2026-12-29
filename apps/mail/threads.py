"""Which conversation a message belongs to: RFC 5322 reply headers, scoped to one route and whoever holds it now."""
from __future__ import annotations

import re

from django.db.models import Q

from . import ses
from .models import MailMessage, MailRoute, MailThread

_IDS = re.compile(r"<[^<>\s]+>")


def cited(references: str, in_reply_to: str) -> Q | None:
    """The messages these reply headers name, as a MailMessage filter; None when they name none."""
    ids = set(_IDS.findall(f"{references or ''} {in_reply_to or ''}"))
    if not ids:
        return None
    match = Q()
    for i in ids:
        match |= Q(message_id__iexact=i)
        # SES replaces the Message-ID canopy wrote on an outbound message, so a reply
        # to one cites SES's id: match it to the message's recorded `ses_message_id`.
        if sid := ses.ses_id_of(i):
            match |= Q(ses_message_id=sid)
    return match


def held(route: MailRoute) -> dict:
    """The threads that are the address's holder's own, as MailThread lookups: the agent's, or the person's it
    forwards to. A route is edited in place, so one an earlier holder left names it too, and new mail in there
    would reach whoever may read theirs."""
    if route.kind == MailRoute.FORWARD:
        return {"route": route, "workspace": route.workspace_id, "owner": route.forward_to_id}
    return {"route": route, "workspace": route.workspace_id, "owner__isnull": True, "agent_slug": route.agent.slug}


def place(route: MailRoute, parsed) -> MailThread:
    match = cited(" ".join(parsed.references), parsed.in_reply_to)
    if match is not None:
        hit = (MailMessage.objects.filter(match, thread__in=MailThread.objects.filter(**held(route)))
               .select_related("thread").order_by("-created_at").first())
        if hit is not None:
            return hit.thread
    return start(route, parsed)


def start(route: MailRoute, parsed, *, spam: bool = False) -> MailThread:
    return MailThread.objects.create(workspace=route.workspace, route=route, spam=spam,
                                     owner=route.forward_to if route.kind == MailRoute.FORWARD else None,
                                     subject=parsed.subject[:998])


def keep_holder(route: MailRoute) -> None:
    """Before an address leaves the agent that has it, for another use or for good: its threads are that agent's
    now, not the one's it had when they began, so nobody gains them. A person's own thread stays theirs."""
    if route.agent_id is not None:
        slug = route.agent.slug
        (MailThread.objects.filter(route=route, owner__isnull=True)
         .exclude(agent_slug=slug).update(agent_slug=slug))


def on_route_removed(sender, instance: MailRoute, **kwargs) -> None:
    """`pre_delete`, so an address that goes with its domain or agent counts too."""
    keep_holder(instance)
