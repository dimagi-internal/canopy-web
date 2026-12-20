"""When a person last opened a session — what `feed.attention`'s `unseen` compares the
agent's newest output against (`SessionSeen`).

Stamped by the session's detail read (`GET /api/canopy-sessions/{id}`), the read every
surface makes when a person opens a session. An agent's own login and a read through the
brain's project leg never stamp: neither is a person looking."""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from apps.agents.models import Agent

from .models import SessionSeen

logger = logging.getLogger(__name__)


def mark(session, user, *, at=None) -> None:
    """`user` has seen `session` as of now. Best-effort: never fails the read."""
    if not getattr(user, "is_authenticated", False) or getattr(user, "pk", None) is None:
        return
    if Agent.objects.filter(user_id=user.pk).exists():
        return  # an agent reading its own work is not a person seeing it
    try:
        with transaction.atomic():  # a savepoint: a lost race must not poison the read's transaction
            SessionSeen.objects.update_or_create(session=session, user=user,
                                                 defaults={"seen_at": at or timezone.now()})
    except Exception:  # noqa: BLE001 — a seen mark is never worth a failed read
        logger.exception("seen mark failed for %s", session.pk)
