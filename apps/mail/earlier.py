"""What was said on a team's conversation before one of its agents was on it.

A thread is one mailbox's copy, so an agent that joins a team mid-conversation starts with the
newest message alone: no question, no attachments. Its teammates hold the rest. `messages` finds
it, for `get_mail_thread` to return beside the thread's own messages (`earlier`).

Only mail that went to the whole team (its address on To or Cc), so a teammate's side
conversation stays theirs; and only mail the person writing now was on, so a newcomer to a
thread is never answered from what was said without them. docs/architecture/mail.md.
"""
from __future__ import annotations

from email.utils import getaddresses

from . import domains, ses, threads
from .models import MailMessage, MailRoute


def _key(m: MailMessage) -> str:
    """One email, whichever mailbox's copy: SES's id when it sent it, else the Message-ID."""
    return (m.ses_message_id or ses.ses_id_of(m.message_id) or m.message_id).lower()


def _on(m: MailMessage) -> set[str]:
    return {a.strip().lower() for _, a in getaddresses([m.from_addr, *(m.to or []), *(m.cc or [])]) if a}


def messages(thread) -> list[MailMessage]:
    """The team mail from before `thread`'s first message, oldest first, each email once.
    [] for a thread that starts its conversation, or outside a team with an address."""
    if thread.owner_id is not None or thread.spam:
        return []
    team = (MailRoute.objects.filter(workspace=thread.workspace_id, kind=MailRoute.TEAM)
            .select_related("domain").first())
    first = thread.messages.order_by("created_at", "pk").first() if team else None
    cited = threads.cited(first.references, first.in_reply_to) if first else None
    if cited is None:
        return []
    copies = (MailMessage.objects.filter(cited, thread__workspace=thread.workspace_id, thread__owner__isnull=True,
                                         thread__spam=False, thread__trashed_at__isnull=True)
              .exclude(thread=thread).values("thread"))
    writer = first.from_addr.strip().lower()
    # A teammate was on all of the team's mail through its address, though no header names it.
    teammate = any(writer in {a["address"] for a in domains.agent_addresses(r.agent)}
                   for r in domains.team_agent_routes(team))
    seen = {_key(m) for m in thread.messages.all()}
    out = []
    for m in (MailMessage.objects.filter(thread__in=copies, created_at__lt=first.created_at)
              .prefetch_related("attachments").order_by("created_at", "pk")):
        on = _on(m)
        if _key(m) in seen or team.address.lower() not in on or not (teammate or writer in on):
            continue
        seen.add(_key(m))
        out.append(m)
    return out
