"""The agent dispatched to fix one failure investigation (`sent_to_fix`): what it may do with it, and what it sees.

It reads it and resolves it; handing it to a person stays with whoever handles investigations (`auto_debug.can_handle`).
The latest raw note can quote a conversation, or be the agent's own reply in it, so it is served only when the agent may
read the turn it came from (`turn_access.can_read_turn_content`) or when canopy wrote it, as `investigation_view` does
for a person. The normalized note is made from the same words and goes with it, except the runner's own closing line
(`turn ended: …`). What was asked of a person is never shown. The failing machine's own fields and the failed turns'
metadata always are."""
from __future__ import annotations

import re
import uuid

from ninja.errors import HttpError

from . import auto_debug, investigation_view, sent_to_fix, turn_access, turn_asker, turn_status
from .models import FailureInvestigation, SentToFix, Turn

WITHHELD = ("(Not shown: it may quote a conversation you cannot read. Work from `failed_turns`, `evidence` and what "
            "you were sent with, or ask whoever sent you.)")
#: Where `auto_debug.resolve` keeps, on the resolution, what a person had been asked to do.
_ASKED = re.compile(r"\s*\bIt needed: .*", re.DOTALL)


def _handles(user, inv: FailureInvestigation) -> bool:
    return auto_debug.can_handle(user, inv.workspace_id) or (inv.is_product and auto_debug.is_investigator(inv, user))


def sender(request, investigation_id: int) -> sent_to_fix.Sender:
    """Who sends an agent to fix it: someone who may resolve it themselves."""
    inv = FailureInvestigation.objects.filter(pk=investigation_id).first()
    allowed, turn = sent_to_fix.sender_turn(request)
    if inv is None or not allowed or not _handles(request.user, inv):
        raise HttpError(404, f"investigation {investigation_id} not found")
    person = turn_asker.accountable_person(turn) if turn is not None else request.user
    return sent_to_fix.Sender(user=request.user, person=person, workspace=inv.workspace_id)


def was_sent(request, inv: FailureInvestigation | None) -> bool:
    if inv is None:
        return False
    row = sent_to_fix.assigned(request, SentToFix.INVESTIGATION, inv.pk, inv.workspace_id)
    return row is not None and _handles(row.sent_by, inv)


def shown(user, inv: FailureInvestigation) -> FailureInvestigation:
    """`inv` as the agent sent to fix it sees it. Changes the instance for the answer only: never save it after."""
    if not _reads_note(user, inv):
        inv.sample_note = WITHHELD
        if not (inv.normalized_note or "").startswith(turn_status.ENDED_PREFIX):
            inv.normalized_note = WITHHELD
    inv.ask, inv.found, inv.handler = "", "", None    # what was written to the person it is with, and who that is
    inv.resolution_note = _ASKED.sub("", inv.resolution_note or "")
    return inv


def _reads_note(user, inv: FailureInvestigation) -> bool:
    if investigation_view.written_by_canopy(inv):
        return True
    try:
        latest = uuid.UUID(str((inv.turn_ids or [""])[-1]))
    except ValueError:
        return False
    turn = Turn.objects.select_related("agent", "chat_session__agent").filter(pk=latest).first()
    return turn is not None and turn_access.can_read_turn_content(user, turn)


sent_to_fix.register(SentToFix.INVESTIGATION, sender)
