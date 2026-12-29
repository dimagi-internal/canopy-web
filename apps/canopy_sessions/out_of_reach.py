"""A managed session its managing agent cannot open.

An agent may hand work to an agent of a workspace it is not in (`approvals.kinds.agent_work_request`, on its person's
yes). The session that starts is managed by the agent that asked, and it hears each report, but the tenant gate keeps
its login out of that workspace. Told what every managing agent is told (answer it there, close it when it is done), it
tries, is answered 404, and asks its person to tidy up a session canopy closes by itself (`reaper`, `child_signals`).
So the messages about such a session say what it can do instead (`note`), and its close is answered with why (`refusal`).
Nothing here lets anybody in.
"""
from __future__ import annotations

from apps.workspaces import links
from apps.workspaces import services as wsvc

from . import ownership
from .models import Session

#: `close_session`'s stable reason for it.
OUT_OF_REACH = "out_of_reach"

_CLOSES = ("canopy closes it once its work is done, and whoever runs it there looks after what is left. Do not try to "
           "close it, and do not ask the person to.")


def is_out_of_reach(child) -> bool:
    """Whether the agent managing `child` (a session, or a turn that never got one) is outside its workspace."""
    if isinstance(child, Session):
        owner, where = child.owner_agent, child.workspace_id
    else:
        owner, where = child.parent_turn.acting_agent if child.parent_turn_id else None, child.tenant_slug
    return bool(child.ownership == ownership.MANAGED and owner is not None and owner.user_id and where
                and not wsvc.is_member(owner.user, where))


def note(child) -> str:
    """What a message about `child` adds for an agent that cannot open it, or ""."""
    if not is_out_of_reach(child):
        return ""
    page = (links.scoped_url_or_none(child.workspace_id, f"/sessions/{child.pk}") or ""
            if isinstance(child, Session) else "")
    return ("That session is in a workspace you are not in, so you cannot open it, write in it, answer it or close it: "
            f"where this message says to, you cannot. {_CLOSES} An answer it waits for is the person's to give there"
            f"{f': {page} .' if page else '.'} More work for it is a new request (create_work_request).")


def refusal(user, session_id) -> dict | None:
    """What `close_session` answers `user`, an agent managing `session_id` from outside its workspace; None for anyone
    else."""
    agent = ownership.agent_of_login(user)
    if agent is None:
        return None
    child = (Session.objects.select_related("owner_agent__user")
             .filter(pk=session_id, ownership=ownership.MANAGED, owner_agent=agent).first())
    if child is None or not is_out_of_reach(child):
        return None
    closed = child.status == Session.ARCHIVED
    return {"ok": False, "closing": False, "reason": "already_closed" if closed else OUT_OF_REACH,
            "detail": "canopy closed it already." if closed else
            f"This session is in a workspace you are not in, so it is not yours to close. {_CLOSES}"}
