"""A confined email turn reads and answers its OWN thread, and nothing else, with its caller token.

An agent's email turn from a caller (read mode, or any confined profile) holds a `cct_` caller
token and no login: canopy-web refuses such a turn the agent's own login on purpose. On a Gmail
mailbox the turn still reads and answers the thread that woke it (`gog` with its confined mail
env); on a canopy-hosted (SES) mailbox the thread lives here, so without this the turn could not
even read the message it was asked to answer.

So the token reaches exactly three requests, all about the thread the turn itself is about (its
`origin_ref.thread_id`, set when the mail woke the agent — `agent_mail._wake`):

* ``GET /api/mail/resolve?thread=<it>`` — which backend serves it;
* ``GET /api/mail/threads/<ws>/<it>`` — read it;
* ``POST /api/mail/threads/<ws>/<it>/reply`` — answer it, only to people already on it
  (`check_reply`), with no Bcc and no attachment.

Only for a CONFINED, non-sensitive turn that came from email, whose acting agent owns the thread's
mailbox and has its own active login. Any other mail request from such a turn (another thread,
a list, a new message, a state change, an address lookup) is refused here with one message. Any
other token (a scoped one, a sensitive or non-email turn's) never comes here and meets the
middleware's own rules, as before. The request runs as
the agent's own login, the identity its mailbox answers as, but `confine` holds every view it
reaches to that one thread.
"""
from __future__ import annotations

import re
import uuid as uuidlib
from email.utils import getaddresses

from django.http import HttpRequest
from ninja.errors import HttpError

#: Set on a request this module let in: the pk of the one thread it may touch.
REQUEST_ATTR = "caller_mail_thread"

_MAIL = re.compile(r"^/api/(?:w/[^/]+/)?mail/")
_RESOLVE = re.compile(r"^/api/(?:w/[^/]+/)?mail/resolve/?$")
_THREAD = re.compile(r"^/api/(?:w/[^/]+/)?mail/threads/[^/]+/(?P<uuid>[^/]+?)(?P<reply>/reply)?/?$")

REFUSAL = ("a confined turn's caller token reaches canopy's mail only to read, and reply on, the "
           "one email thread that started the turn, from the agent's own mailbox; this request "
           "is not that")


def _key(value: str) -> str | None:
    try:
        return str(uuidlib.UUID(str(value)))
    except (ValueError, TypeError):
        return None


def _asked_thread(request: HttpRequest) -> str | None:
    """The thread one of the three allowed requests names, or None for any other request."""
    path, method = request.path_info, request.method.upper()
    if method == "GET" and _RESOLVE.match(path):
        if request.GET.get("address"):
            return None
        return _key(request.GET.get("thread", ""))
    m = _THREAD.match(path)
    if m is None:
        return None
    if (method == "GET" and not m.group("reply")) or (method == "POST" and m.group("reply")):
        return _key(m.group("uuid"))
    return None


def decide(grant, request: HttpRequest):
    """For the bearer middleware (`tokens.middleware.caller_token_own_thread`): None when this
    request is not a confined token's mail request (the middleware's own rules apply), else
    ``(login, None)`` to sign it in as the agent's login, or ``(None, reason)`` to refuse it."""
    from apps.harness.models import Turn  # noqa: PLC0415 — only a caller token's mail request pays for it

    from .models import MailRoute, MailThread  # noqa: PLC0415 — idem

    turn = grant.turn
    if (grant.all_tools or grant.sensitive or not turn.capability
            or turn.origin != Turn.ORIGIN_EMAIL or not _MAIL.match(request.path_info)):
        return None             # not this rule's: the token is refused as before
    refused = (None, REFUSAL)
    own = _key((turn.origin_ref or {}).get("thread_id") or "")
    asked = _asked_thread(request)
    if own is None or asked is None or asked != own:
        return refused
    agent = turn.acting_agent
    login = agent.user if agent is not None and agent.user_id else None
    if login is None or not login.is_active:
        return refused
    thread = (MailThread.objects.filter(uuid=own, owner__isnull=True, route__kind=MailRoute.AGENT,
                                        route__agent=agent).only("pk").first())
    if thread is None:
        return refused
    setattr(request, REQUEST_ATTR, thread.pk)
    return login, None


def confine(request: HttpRequest, thread) -> None:
    """Inside a view: a request this module let in touches its one thread only."""
    allowed = getattr(request, REQUEST_ATTR, None)
    if allowed is not None and thread.pk != allowed:
        raise HttpError(403, REFUSAL)


def confined(request: HttpRequest) -> bool:
    return getattr(request, REQUEST_ATTR, None) is not None


def _addresses(values) -> set[str]:
    return {a.strip().lower() for _, a in getaddresses([str(v) for v in values or []]) if "@" in a}


def participants(thread) -> set[str]:
    """Everyone already on the thread (From, To and Cc of its messages), minus the agent's own
    addresses: the only people a caller token's reply may write to."""
    from . import domains  # noqa: PLC0415 — only a caller token's reply pays for it

    seen: set[str] = set()
    for m in thread.messages.all().only("from_addr", "to", "cc"):
        seen |= _addresses([m.from_addr, *(m.to or []), *(m.cc or [])])
    own = {(thread.address or "").lower()}
    agent = thread.route.agent if thread.route_id and thread.route.agent_id else None
    if agent is not None:
        own |= {a["address"] for a in domains.agent_addresses(agent)}
    return seen - own


def check_reply(request: HttpRequest, thread, *, to, cc, bcc, attachments) -> None:
    """A caller token's reply never widens the thread's audience: To and Cc are people already
    on it, no Bcc, no attachment (403 otherwise). A no-op for any other request."""
    if not confined(request):
        return
    if bcc:
        raise HttpError(403, "a confined turn's reply cannot Bcc anyone: it answers the people "
                             "already on the thread")
    if attachments:
        raise HttpError(403, "a confined turn's reply cannot attach files")
    on_thread = participants(thread)
    outside = sorted(_addresses([*(to or []), *(cc or [])]) - on_thread)
    if outside or not _addresses(to):
        raise HttpError(403, "a confined turn's reply goes only to people already on the thread; "
                             f"not on it: {', '.join(outside) or '(no recipient)'}")
