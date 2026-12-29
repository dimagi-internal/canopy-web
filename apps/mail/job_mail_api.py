"""The mail a plain job was allowed to read (`harness.job_access`, `read_mail`): the threads of the
addresses named to it, and nothing else of the mailbox app. Read only, reading marks nothing read,
and no attachment can be downloaded: a download link would outlive the run."""
from __future__ import annotations

import uuid as uuidlib

from django.db.models import OuterRef, Subquery
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.api.pagination import clamp_offset
from apps.api.route_gates import gate
from apps.harness import job_access

from .models import MailMessage, MailThread

router = Router(tags=["mail"])


class JobMailThreadOut(Schema):
    thread_id: str
    address: str
    subject: str
    message_count: int
    unread: bool
    archived: bool
    last_message_at: str
    #: The newest message's direction: `in` (they wrote last) or `out` (the agent answered).
    newest: str


class JobMailThreadListOut(Schema):
    items: list[JobMailThreadOut]
    has_more: bool


class JobMailMessageOut(Schema):
    direction: str
    message_id: str
    from_addr: str
    from_name: str
    to: list[str]
    cc: list[str]
    subject: str
    text: str
    created_at: str
    #: Names only.
    attachments: list[str]


class JobMailThreadReadOut(JobMailThreadOut):
    messages: list[JobMailMessageOut]


def _holder(request: HttpRequest) -> job_access.Holder:
    h = job_access.holder(request)
    if h is None:
        raise HttpError(404, "not found")
    return h


def _threads(h: job_access.Holder):
    """The agent's own live threads: never a person's kept copy, nor Spam or Trash."""
    newest = MailMessage.objects.filter(thread=OuterRef("pk")).order_by("-created_at", "-pk")
    return (MailThread.objects.filter(workspace=h.agent.workspace_id, agent_slug=h.agent.slug, owner__isnull=True,
                                      spam=False, trashed_at__isnull=True)
            .annotate(_newest=Subquery(newest.values("direction")[:1])))


def _out(t) -> dict:
    return {"thread_id": str(t.uuid), "address": t.address, "subject": t.subject, "message_count": t.message_count,
            "unread": t.unread, "archived": t.archived, "newest": t._newest or "",
            "last_message_at": t.last_message_at.isoformat() if t.last_message_at else ""}


@router.get("/job-access/mail/threads", response=JobMailThreadListOut, auth=None,
            summary="A running job lists the mail threads of an address it was named")
@gate("signed-link")
def job_mail_threads(request: HttpRequest, address: str, archived: bool = False, offset: int = 0,
                     limit: int = 100) -> dict:
    """With the job's token in `X-Canopy-Job`. Newest first, at most 200 a page. 404 for any address
    the job was not named, and once the job is over."""
    h = _holder(request)
    if not h.may_read_mail(address):
        raise HttpError(404, "not found")
    offset, limit = clamp_offset(offset), min(max(limit, 1), 200)
    page = list(_threads(h).filter(address__iexact=address.strip(), archived=archived)[offset:offset + limit + 1])
    return {"items": [_out(t) for t in page[:limit]], "has_more": len(page) > limit}


@router.get("/job-access/mail/threads/{uuid}", response=JobMailThreadReadOut, auth=None,
            summary="A running job reads one mail thread of an address it was named")
@gate("signed-link")
def job_mail_thread(request: HttpRequest, uuid: str) -> dict:
    """With the job's token in `X-Canopy-Job`. 404 for a thread of any other address."""
    h = _holder(request)
    try:
        t = _threads(h).filter(uuid=uuidlib.UUID(uuid)).first()
    except ValueError:
        t = None
    if t is None or not h.may_read_mail(t.address):
        raise HttpError(404, "not found")
    return {**_out(t), "messages": [
        {"direction": m.direction, "message_id": m.message_id, "from_addr": m.from_addr, "from_name": m.from_name,
         "to": m.to, "cc": m.cc, "subject": m.subject, "text": m.text, "created_at": m.created_at.isoformat(),
         "attachments": [a.filename for a in m.attachments.all()]}
        for m in t.messages.prefetch_related("attachments")]}
