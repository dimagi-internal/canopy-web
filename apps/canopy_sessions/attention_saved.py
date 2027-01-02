"""Work canopy saved from a closed session of yours when its computer was replaced (`closed_work.py`).

Also of an idle one that moved with its computer and was closed since. You are told what there is and how
to get it back, until you write in the session (which brings it back) or hide the row. The copy is kept
until then, with no time limit (`handoff.undecided_q`). A snapshot with nothing of its own in it is not listed.
"""
from __future__ import annotations

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access, closed_work, handoff

LIMIT = 100


def _what(h) -> str:
    """"2 commits and 3 changed files", or "" for work that is neither."""
    size = handoff.sizes(h)
    parts = [f"{n} {what}{'' if n == 1 else 's'}" for n, what in
             ((size["commits"], "commit"), (size["files"], "changed file"),
              (len((h.manifest or {}).get("held") or []), "held item")) if n]
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    readable = access.readable_sessions(user, workspace_slugs=slugs)
    out = []
    for h in closed_work.saved(user).filter(session__in=readable.values("pk"))[:LIMIT]:
        if not handoff.own_work({**(h.manifest or {}), "skipped": []}):
            continue
        s, private = h.session, sensitivity.is_sensitive(h.session)
        what = _what(h) or "some files"
        out.append(AttentionRow(
            key=f"saved_work:{h.pk}",
            kind="saved_work",
            state=YOUR_MOVE,
            reason="Work saved from a closed session",
            title=("A private conversation" if private else (s.title or "A closed session"))[:200],
            body=(f"It was closed with {what} that had not been pushed, and its computer has been replaced. canopy keeps "
                  "a copy. Write in the session to get it back, or delete the session if you do not need it."),
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            last_activity_at=h.captured_at or h.created_at,
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        ))
    return out
