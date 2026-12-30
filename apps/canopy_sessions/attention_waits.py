"""Work you asked for by email that will not go on by itself: its session was closed while it waited (`pr_watches.py`).

A closed conversation is not started again, and nothing on the mail thread says that it was closed. You are told what it
waited for, for `SHOWN_FOR` or until the session is open again or you hide the row.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access, mail_work, pr_watches
from .models import PullRequestWatch, Session

SHOWN_FOR = dt.timedelta(days=14)
LIMIT = 50


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    readable = access.readable_sessions(user, workspace_slugs=slugs)
    waits = (PullRequestWatch.objects
             .filter(outcome=pr_watches.SESSION_CLOSED, ended_at__gte=timezone.now() - SHOWN_FOR, accountable=user,
                     session__status=Session.ARCHIVED, session__in=readable.values("pk"))
             .select_related("session__agent").order_by("-ended_at")[:LIMIT])
    out = {}
    for watch in waits:
        s = watch.session
        if s.pk in out or not mail_work.thread_of(s):
            continue
        private = sensitivity.is_sensitive(s)
        what = "a time" if watch.until == PullRequestWatch.TIME else pr_watches.link(watch)
        out[s.pk] = AttentionRow(
            key=f"wait_stopped:{watch.pk}",
            kind="wait_stopped",
            state=YOUR_MOVE,
            reason="Closed before it was done",
            title=("A private conversation" if private else (s.title or "Work you asked for by email"))[:200],
            body=(f"You asked for this by email. It was waiting for {what} when its session was closed, so nobody goes on "
                  "with it. Reply on that email if you still need it."),
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            last_activity_at=watch.ended_at,
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        )
    return list(out.values())
