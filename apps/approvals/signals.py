"""What approvals does when something below it happens."""
from __future__ import annotations

from django.dispatch import receiver

from apps.harness.signals import session_content_deleted

from .models import ApprovalRequest


@receiver(session_content_deleted, dispatch_uid="approvals_session_content_deleted")
def _forget_words(sender, session, **kwargs) -> None:
    """A person deleted a session's words: a request filed from it keeps what was decided (its typed
    action and outcome) and loses what was said (the asker's reason and the quotes)."""
    ApprovalRequest.objects.filter(session=session).update(reason="", evidence=[])
