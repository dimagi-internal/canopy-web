"""A managed child whose turn failed or was lost tells the conversation that started it.

Its parent's agent drives it and waits for its result, and a turn that ends without one
says nothing by itself. One message per child goes into the parent as a turn there, so the
agent can look and start the work again. It names the child and how its turn ended, never
what the child said, but for the updates it sent with nothing new for the person that no turn there has finished with
(`held_reports`): the parent has not heard those. The message is canopy's own (`initiator.system`), accountable to the
person behind the parent's turn, and is not sent where that person can no longer write, or
into a closed parent, or about a child somebody else took up after it was closed (`reopened.py`).
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.dispatch import receiver

from apps.harness import initiator as who
from apps.harness import repeat, sensitivity
from apps.harness.models import Turn
from apps.harness.signals import turn_closed
from apps.workspaces import links

from . import access, held_reports, lineage, out_of_reach, ownership, reopened, send_paths
from .models import Session

logger = logging.getLogger(__name__)
VIA = "child_failed"


@receiver(turn_closed, dispatch_uid="chat_parent_hears_a_failed_child")
def _on_turn_closed(sender, turn, **kwargs):
    if turn.status in (Turn.FAILED, Turn.LOST):
        transaction.on_commit(lambda: tell_parent(turn.pk))


def tell_parent(turn_id) -> Turn | None:
    """Send the parent its one message about this turn's session. Returns the parent's turn,
    or None when there is nobody to tell. Never raises: the turn has already ended."""
    try:
        with transaction.atomic():
            return _tell_parent(turn_id)
    except Exception:  # noqa: BLE001 — telling the parent is never worth a failed close
        logger.exception("could not tell the parent about turn %s", turn_id)
        return None


def _tell_parent(turn_id) -> Turn | None:
    turn = Turn.objects.select_related(
        "chat_session", "canopy_session", "parent_session", "parent_turn__initiator_user").get(pk=turn_id)
    # A dispatched turn that ended before its runner made a session is its own child.
    child = turn.home_session or turn
    parent = child.parent_session
    person = child.parent_turn.initiator_user if child.parent_turn_id else None
    if (child.ownership != ownership.MANAGED or parent is None or parent.status == Session.ARCHIVED
            or (child is not turn and child.status == Session.ARCHIVED)
            or person is None or not access.can_write(person, parent) or reopened.by_others(child)):
        return None
    page = "" if child is turn else links.scoped_url_or_none(child.workspace_id, f"/sessions/{child.pk}") or ""
    held = [] if child is turn or sensitivity.is_sensitive(child) else held_reports.not_given(child)
    before = held_reports.quoted(held)
    _message, sent = send_paths.send_from(
        "canopy", session=parent, user=person, runner_requirements=(), chat_surface=False,
        initiator=repeat.limited(who.system(via=VIA, accountable=person), child.parent_turn),
        client_id=f"{VIA}-{child.pk}",   # one message per child, however often it fails
        text=(f"Automatic message from canopy: a turn of work you started from here and are managing ended "
              f"{turn.status}, so it will not finish by itself. "
              + (f"Session: {page or child.pk}. " if child is not turn else "It never got a session. ")
              + f"Turn: {turn.pk}. Check what it got done, then start it again, close it, or say here that "
              "it stopped. You are told once for each piece of work."
              + (f" Before that it sent {len(held)} update(s) with nothing new for the person (`held_reports` in "
                 f"who_is_asking has them whole): {before}. {lineage.NOT_AGAIN}" if before else "")
              + (f" {far}" if (far := out_of_reach.note(child)) else "")))
    return sent
