"""What approvals does when something below it happens."""
from __future__ import annotations

from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from apps.canopy_sessions import own_chat_notes
from apps.harness.signals import session_content_deleted

from . import services
from .kinds import agent_own_chat_note
from .models import ApprovalRequest


@receiver(session_content_deleted, dispatch_uid="approvals_session_content_deleted")
def _forget_words(sender, session, **kwargs) -> None:
    """A person deleted a session's words: a request filed from it keeps what was decided (its typed
    action and outcome) and loses what was said (the asker's reason and the quotes)."""
    ApprovalRequest.objects.filter(session=session).update(reason="", evidence=[])


@receiver(pre_delete, sender=own_chat_notes.OwnChatNote, dispatch_uid="approvals_own_chat_note_deleted")
def _forget_note(sender, instance, **kwargs) -> None:
    """A note between an agent's own chats is going, with the words of either chat, by retention, or with its person: the
    request it was put to them in loses its words, whatever was decided, and closes if it still waited. Before the row
    goes, so a request being decided now is waited for, in the one order `services.decide` takes the two locks."""
    asked = ApprovalRequest.objects.filter(kind=agent_own_chat_note.SLUG,
                                           idempotency_key=agent_own_chat_note.idempotency_key(instance.pk))
    if asked.update(evidence=[], plan=[agent_own_chat_note.WORDS_GONE], comment=""):
        # After the commit, on its own: `Kind.lapsed` finds the note gone. Lost, the clock does it (`expire_due`).
        for pk in asked.values_list("pk", flat=True):
            transaction.on_commit(lambda pk=pk: services.settle(pk))
