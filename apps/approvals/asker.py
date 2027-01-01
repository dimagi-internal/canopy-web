"""The conversation a request was filed from hears what became of it.

An agent that asks for an approval ends its turn and waits, and a decision on a page, in Slack or in
an email says nothing to that conversation: the approver had to go back and say "approved". One
message per request goes into it as a turn there, when the request is approved, declined, fails or
expires, or when someone took the action directly (`services.supersede`). A plain withdrawal says
nothing: whoever withdrew it knows. An approved AWS role whose keys ran out says so once more, when its
approver makes new ones (`tell_new_keys_safely`): the agent stopped at the expired keys.

The message is canopy's own (`initiator.system`), accountable to the person the conversation's newest
turn works for, and goes only into an open conversation that person may still write in. It gives that
turn nothing the approval did not: the handler has already run.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction

from apps.canopy_sessions import access, child_signals, mail_work, send_paths, staleness
from apps.canopy_sessions.lineage_api import person_behind
from apps.canopy_sessions.models import Session
from apps.harness import initiator as who
from apps.harness import repeat

from . import cards, kinds
from .kinds.agent_work_request import IN_CONVERSATION_VIA
from .models import ApprovalRequest

logger = logging.getLogger(__name__)

VIA = "approval_decided"


def tell_safely(request_id: int) -> None:
    """Never raises: the request is already decided."""
    try:
        with transaction.atomic():
            tell(request_id)
    except Exception:  # noqa: BLE001 — telling the asker is never worth a failed decision
        logger.exception("approvals: could not tell the asking conversation about request %s", request_id)


def tell(request_id: int):
    """Send the one message; the turn it starts, or None when there is nobody to tell."""
    req = ApprovalRequest.objects.select_related("session", "decided_by").filter(pk=request_id).first()
    if req is None or req.is_pending or req.session is None or req.session.status == Session.ARCHIVED:
        return None
    if req.via == IN_CONVERSATION_VIA:
        return None  # that conversation was told as it started (`tell_started`)
    if (req.result or {}).get("session"):
        return None  # the yes itself arrived there, and started its next turn (`kinds.agent_outbound`)
    if req.status == ApprovalRequest.CANCELLED and not (req.result or {}).get("superseded"):
        return None
    try:
        if not kinds.get(req.kind).tells_asker:
            return None
    except kinds.KindError:
        return None
    return _say(req, f"{VIA}-{req.pk}", (
        f"Automatic message from canopy: the approval you asked for here is closed. “{req.title}” "
        f"({cards.page_url(req)}): {_outcome(req)}"))


def tell_parent_safely(request_id: int) -> None:
    """A request an agent's child session filed: the conversation its person is in hears that it waits, with the page
    to approve it on. Never raises: the request is filed."""
    try:
        with transaction.atomic():
            req = ApprovalRequest.objects.select_related("session").filter(pk=request_id).first()
            if req is None or not req.is_pending or not req.asked_in or kinds.is_personal(req.kind):
                return
            child_signals.tell_approval(req.session, key=str(req.pk), title=req.title, url=cards.page_url(req))
    except Exception:  # noqa: BLE001 — telling the parent is never worth failing the filing
        logger.exception("approvals: could not tell the managing conversation about request %s", request_id)


def tell_new_keys_safely(request_id: int, expires_at: dt.datetime) -> None:
    """New keys for an approved AWS role whose last ones had run out. Never raises: they are stored."""
    try:
        with transaction.atomic():
            req = ApprovalRequest.objects.select_related("session").filter(pk=request_id).first()
            if req is None or req.session is None or req.session.status == Session.ARCHIVED:
                return
            _say(req, f"{VIA}-{req.pk}-keys-{int(expires_at.timestamp())}", (
                f"Automatic message from canopy: “{req.title}” ({cards.page_url(req)}) has new keys, good until "
                f"{expires_at.astimezone(dt.UTC):%d %b %H:%M} UTC. Go on with what was waiting for them, if anything "
                "still is."))
    except Exception:  # noqa: BLE001 — telling the asker is never worth failing the renewal
        logger.exception("approvals: could not tell the asking conversation about new keys for %s", request_id)


def tell_started(req: ApprovalRequest, agent) -> bool:
    """Show the person, in the conversation, what their agent just handed on and where to stop it. canopy writes
    it, not the agent. False when it could not be posted: the work must not start then (`live_yes.start`)."""
    p = req.params
    return _say(req, f"work_started-{req.pk}", (
        f"Automatic message from canopy: {req.requested_by_agent.display_name} sent this work to {agent.display_name} "
        f"({agent.workspace.display_name}) from this conversation, and it has started without a passkey.\n"
        f"Work: {p['title']}\nIt covers: {p['covers']}\n"
        f"Read all of it, or stop it: {cards.page_url(req)}")) is not None


def tell_stopped_safely(req: ApprovalRequest) -> None:
    """The person stopped the work: the agent that asked for it hears so. Never raises: it is stopped."""
    try:
        with transaction.atomic():
            if req.session is not None and req.session.status != Session.ARCHIVED:
                _say(req, f"work_stopped-{req.pk}", (
                    f"Automatic message from canopy: {cards.who(req.for_user)} stopped the work “{req.title}” "
                    f"({cards.page_url(req)}). Do not send it again unless they ask."))
    except Exception:  # noqa: BLE001 — telling the asker is never worth a failed stop
        logger.exception("approvals: could not tell the asking conversation that request %s was stopped", req.pk)


def _say(req: ApprovalRequest, client_id: str, text: str):
    """One canopy message into the conversation `req` was filed from; the turn it starts, or None."""
    newest = staleness.driving_turns_of(req.session).order_by("-created_at").first()
    person = person_behind(newest) if newest is not None else None
    if person is None or not access.can_write(person, req.session):
        return None
    _message, turn = send_paths.send_from(
        "canopy", session=req.session, user=person, runner_requirements=(), chat_surface=False,
        initiator=repeat.limited(who.system(via=VIA, accountable=person), newest), client_id=client_id,
        text=text + mail_work.answer_on(req.session))
    return turn


def _outcome(req: ApprovalRequest) -> str:
    said = f" They said: “{req.comment}”." if req.comment and req.decided_by_id else ""
    if (req.status == ApprovalRequest.FAILED or cards.lapsed_why(req)) and not kinds.get(req.kind).tells_asker_why:
        return ("it could not be done, and nothing was changed. The person can read why on its page. Do not do it "
                "another way or ask again unless the person here wants that.")
    if req.status == ApprovalRequest.DONE and {"turn", "turns"} & set(req.result or {}):
        return (f"{cards.outcome_line(req)}{said} canopy started that work in a session of its own, so do not do it "
                "here. It may not be finished yet: check before you go on with anything that needs it.")
    if req.status == ApprovalRequest.DONE:
        return (f"{cards.outcome_line(req)}{said} canopy has already carried out what was approved, so do not do "
                "it again. Go on with what was waiting for it, if you have not already.")
    if req.status == ApprovalRequest.CANCELLED:
        return f"{req.comment} It needs no decision any more. Go on with what was waiting for it."
    if cards.lapsed_why(req):
        return (f"{cards.outcome_line(req)} This approval changed nothing itself. If what you asked for is already in "
                "place, go on with what was waiting for it. If it is not, say so here, and do not do it another way or "
                "ask again unless the person here wants that.")
    return (f"{cards.outcome_line(req)}{said} Nothing was changed. Say so here, and do not do it another way or "
            "ask again unless the person here wants that.")
