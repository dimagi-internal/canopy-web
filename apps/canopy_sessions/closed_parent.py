"""A managed child reports, and the conversation that sent it is closed.

A person closed that conversation, so it is not started again. The report still reaches somebody:

* **The nearest open conversation above** (`above`), when the work came down to the child from there. Every link up to it
  is managed work for the same person: what was handed to a person is theirs, and what a session sent after it was closed
  once and taken up again is news to nobody above it (`reopened.py`). That person must be able to write in it, as for a
  parent, and **nobody new reads the words**: it is an ordinary chat with that person alone, in the same workspace (never
  Slack, email, a contact's, a host site's, confined or private), and everyone who can read it, its agent included, can
  read the closed one (`own_chat_notes.somebody_new`). Asked at each report, never kept.
* **Else the child itself**: its record says it reported, and the person behind the work, who can open it already, finds
  it in their attention list (`attention_finished`) until they open it in their own browser (`opened`) or close it. The words
  are not copied anywhere: they are the child's own. A `blocked` one waits on that list as every blocked session does
  (`attention_blocked`), until it is answered.

No access is given, nothing is sent to anybody, and no closed conversation is opened.
"""
from __future__ import annotations

import time

from django.db import transaction

from apps.harness import sensitivity

from . import access, caller_conversation, lineage, own_chat_notes, reopened
from .models import Session
from .ownership import MANAGED

#: Session metadata on a child whose finished work was kept here: {said, at}, with no `at` once its person opened it.
KEPT_KEY = "report_kept"
#: How many conversations `above` looks up through.
_CHAIN_MAX = 10


def is_closed(child: Session) -> bool:
    return child.parent_session is not None and child.parent_session.status == Session.ARCHIVED


def above(child: Session, person) -> Session | None:
    """The open conversation above `child`'s closed parent that may be told instead, or None: only the nearest open one is
    asked."""
    from .lineage_api import report_person  # noqa: PLC0415 — lineage_api imports this module

    sender = child.parent_session
    if (not access.can_write(person, sender) or access.is_content_deleted(sender) or caller_conversation.is_confined(sender)
            or sensitivity.is_sensitive(sender) or sensitivity.is_sensitive(child)):
        return None
    node, seen = sender, {child.pk}
    for _ in range(_CHAIN_MAX):
        if (node.pk in seen or node.ownership != MANAGED or node.parent_session_id is None
                or report_person(node) != person or reopened.closed_before(node, child.created_at)):
            return None
        seen.add(node.pk)
        node = node.parent_session
        if node.status != Session.ARCHIVED:
            return node if node.pk not in seen and _may_be_told(sender, node, person) else None
    return None


def _may_be_told(sender: Session, target: Session, person) -> bool:
    """Whether `target` may be told what was meant for `sender`."""
    if target.workspace_id != sender.workspace_id or not access.can_write(person, target):
        return False
    if own_chat_notes.somebody_new(sender, target, person):
        return False
    login = target.agent.user_id
    return login is not None and login in own_chat_notes.reached_by(sender)


@transaction.atomic
def note(child: Session, words: list[str] | None) -> None:
    """`child`'s finished work was kept on it: its person's list has it from now. The same words again are not news."""
    locked = Session.objects.select_for_update(of=("self",)).get(pk=child.pk)
    last = (locked.metadata or {}).get(KEPT_KEY)
    if last and lineage.same_words(last.get("said"), words):
        return
    _set(child, locked, {"at": time.time(), "said": words})


@transaction.atomic
def forget(child: Session) -> None:
    """Somebody heard it, or it waits for something else now."""
    if KEPT_KEY in (child.metadata or {}):
        _set(child, Session.objects.select_for_update(of=("self",)).get(pk=child.pk), None)


def _set(child: Session, locked: Session, value: dict | None) -> None:
    meta = {k: v for k, v in (locked.metadata or {}).items() if k != KEPT_KEY}
    if value is not None:
        meta[KEPT_KEY] = value
    Session.objects.filter(pk=locked.pk).update(metadata=meta)
    child.metadata = meta


def opened(session: Session, request) -> None:
    """`session` was opened. By its person, in their own browser, that clears it: a token of theirs may be an agent's."""
    from apps.passkeys import stepup  # noqa: PLC0415 — that app imports this one's neighbours

    from .lineage_api import work_person  # noqa: PLC0415 — lineage_api imports this module

    if "at" in ((session.metadata or {}).get(KEPT_KEY) or {}) and stepup.is_browser(request) and work_person(session) == request.user:
        with transaction.atomic():
            locked = Session.objects.select_for_update(of=("self",)).get(pk=session.pk)
            if (kept := (locked.metadata or {}).get(KEPT_KEY)) and "at" in kept:
                _set(session, locked, {"said": kept.get("said")})
