"""Start work for another agent on the person's words in a live conversation, without their passkey.

A work request (`api_work_requests.py`) waits for the person to read it and touch their passkey. A person
who is already talking to the agent that asks may choose to skip that, for one pair of their agents at a time
(`StartAtOnce`: off by default, turned on in a browser with their passkey, `api_start_at_once.py`).

`why_not` is the whole rule, and every fact in it is canopy-web's own. The asking agent's claim that the person
agreed is never one of them. When any part fails, nothing starts and the request waits for the passkey as before.
What it cannot prove is that the brief matches what the person said: the agent writes the brief. So the choice is
the person's, per pair; canopy posts what was sent into the conversation, in its own words, before anything runs;
the person can stop it (`stop`); and the yes it carries is marked (`dispatch_approval.IN_CONVERSATION`), goes no
further than that one turn, and never covers the riskiest things.
"""
from __future__ import annotations

import datetime as dt
import re

from django.db import transaction
from django.utils import timezone

from apps.canopy_sessions import control, staleness
from apps.harness import dispatch_approval
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.models import Turn
from apps.harness.routing import EXECUTING

from . import asker, services
from .kinds.agent_work_request import IN_CONVERSATION_VIA as VIA
from .models import ApprovalEvent, ApprovalRequest, StartAtOnce

#: How lately the person must have written in the conversation to count as in it.
PRESENT = dt.timedelta(hours=1)
#: Words in a request's title or scope that keep the passkey: deleting, secrets, access, money. Broad on
#: purpose: a false match costs one passkey touch. It reads what the person is TOLD the yes covers; a turn started
#: here is also told its yes never covers these, and canopy's own passkey steps for them stand as before.
RISKY = re.compile(r"\b(?:" + "|".join((
    r"delet\w*", r"eras\w*", r"wip(?:e|es|ed|ing)", r"purg\w*", r"destroy\w*", r"drop(?:s|ped|ping)?", r"remov\w*",
    r"secrets?", r"passwords?", r"passphrases?", r"passkeys?", r"credentials?", r"tokens?", r"keys?", r"vaults?",
    r"access\w*", r"permissions?", r"admins?", r"administrators?", r"owners?", r"ownership", r"roles?", r"members?",
    r"membership", r"invit\w*", r"shar(?:e|es|ed|ing)", r"grant\w*", r"revok\w*",
    r"pay(?:s|ing|ments?)?", r"paid", r"buy(?:s|ing)?", r"bought", r"purchas\w*", r"spend\w*", r"spent", r"money",
    r"bill(?:s|ing)?", r"invoices?", r"refund\w*", r"subscri\w*", r"donat\w*", r"order(?:s|ed|ing)?", r"budgets?",
)) + r")\b", re.IGNORECASE)


def pair(user, from_agent, to_agent) -> StartAtOnce | None:
    return StartAtOnce.objects.filter(user=user, from_agent=from_agent, to_agent=to_agent,
                                      revoked_at__isnull=True).first()


def _typed_here(turn, person) -> bool:
    """`person` typed this message themselves, signed in to canopy's own chat. Not a token, Slack, email, a host
    site's panel, or a message canopy or another agent put there in their name."""
    return (turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT and turn.initiator_kind == who.USER
            and turn.initiator_user_id == person.pk and turn.initiator_via == "chat"
            and turn.initiator_assurance == who.SESSION)


def why_not(ob, agent, session, *, words: str) -> str:
    """Why `ob.agent`'s request for `agent` must wait for the person's passkey; "" when it may start now.
    `ob`: the person and turn canopy-web worked out from the login (`turn_asker.check`). The caller has checked
    their standing on `agent` and that the conversation is not sensitive; `execute` asks the first again."""
    person, turn = ob.user, ob.turn
    if pair(person, ob.agent, agent) is None:
        return (f"{person.email} has not let {ob.agent.slug} start work for {agent.slug} at once "
                "(theirs to turn on, in Settings > Agents)")
    if not ob.agent.is_admin(person):
        return f"{person.email} does not run {ob.agent.slug}"
    if session is None or not _typed_here(turn, person):
        return f"{person.email} did not type the message this turn answers in canopy's own chat"
    if turn.status not in EXECUTING:
        return f"the turn {person.email} started is over"
    turns = staleness.driving_turns_of(session)
    if turns.filter(initiator_kind__in=(who.CONTACT, who.AGENT, who.UNKNOWN)).exists() or turns.filter(
            initiator_kind=who.USER).exclude(initiator_user=person).exists():
        return f"someone other than {person.email} has written in this conversation"
    recent = turns.filter(initiator_user=person, created_at__gte=timezone.now() - PRESENT)
    if not any(_typed_here(t, person) for t in recent):
        return f"{person.email} last wrote here more than an hour ago"
    risky = RISKY.search(words)
    if risky:
        return (f"it mentions \u201c{risky.group(0)}\u201d: deleting, secrets, access and money always take the "
                "person's passkey")
    return ""


class _NotStarted(Exception):
    pass


def start(person, agent, filing: dict) -> ApprovalRequest | None:
    """File the request and start it in one step, showing the person what was sent. All of it or none: when the
    work cannot start, or its notice cannot be posted, nothing is kept and the answer is None."""
    try:
        with transaction.atomic():
            req, created = services.create(**filing)
            if not created:
                return req  # the same request, filed at the same moment
            req = services.decide(req.pk, person, "approve", via=VIA, in_conversation=True)
            if req.status != ApprovalRequest.DONE or not asker.tell_started(req, agent):
                raise _NotStarted
            return req
    except (_NotStarted, services.ApprovalError):
        return None


def stop(request_id: int, person) -> ApprovalRequest:
    """Stop the work a done request started, and take back the yes its turn carries. Safe to repeat: the work may
    have been woken since."""
    with transaction.atomic():
        req = ApprovalRequest.objects.select_for_update(of=("self",)).get(pk=request_id)
        turn = Turn.objects.filter(pk=(req.result or {}).get("turn")).select_related(
            "chat_session", "canopy_session").first()
        by = control.person_name(person)
        if turn is not None:
            dispatch_approval.withdraw(turn)
            session = turn.canopy_session or turn.chat_session
            if session is None or not control.stop_session(session, by=by, user=person):
                if turn.status in Turn.NON_TERMINAL:
                    harness.cancel_turn(turn, by=by)
        first = not (req.result or {}).get("stopped_at")
        if first:
            req.result = {**(req.result or {}), "stopped_at": timezone.now().isoformat()}
            req.save(update_fields=["result", "updated_at"])
            ApprovalEvent.objects.create(request=req, kind=ApprovalEvent.STOPPED, actor=person)
            transaction.on_commit(lambda: asker.tell_stopped_safely(req))
    return req
