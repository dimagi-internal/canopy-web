"""How a person reads which session a notice is about: its agent and who started it.

A session's task key (`SessionHandoff.source_session_key`) and its id are exact but
say nothing to the person who has to act. Alerts and problem lines name a session
as "Ada session started by Jonathan Jackson", with its title when it has one.
"""
from __future__ import annotations


def person_name(user) -> str:
    if user is None:
        return ""
    return (user.get_full_name() or "").strip() or user.email or user.get_username()


def session_label(session, *, title: bool = True) -> str:
    """`'Ada session started by Jonathan Jackson ("Fix the reaper")'`. Reads
    `session.agent` and `session.created_by`: select them with the session. `title=False`
    for a line with a length limit (a fleet replacement's `problem`)."""
    agent = session.agent.display_name if session.agent_id else ""
    who = person_name(session.created_by) if session.created_by_id else ""
    label = f"{agent} session" if agent else "A session"
    if who:
        label += f" started by {who}"
    if title and session.title:
        label += f' ("{session.title}")'
    return label


def listed(labels: list[str], limit: int = 3) -> str:
    """The first `limit`, then "and N more"."""
    more = len(labels) - limit
    return "; ".join(labels[:limit]) + (f"; and {more} more" if more > 0 else "")
