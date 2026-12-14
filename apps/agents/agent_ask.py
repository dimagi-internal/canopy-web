"""One agent asking another, across the workspaces of one organisation, through an agent task.

Two agents of one tenant tree often live in different workspaces (`connect` below `dimagi`), and an agent
is a member only where somebody made it one. Without this, the one way to ask was to email the other agent
and be answered as an outside sender. Here the ask is an agent task (`apps/agent_tasks`), and the asking
agent holds EXACTLY what its verified mail would have given it: THE rule (`turn_context`) grades it on the
target's own access list as a known, proven sender (`known_sender`: its contact and domain lines match, as
they match that mail). Nothing is granted here and no line is added: a target whose list gives a known
sender nothing refuses it, and only a line that says write makes the turn full.

Only for an agent's own login, only for an agent task canopy itself wrote (`task_of` reads the row, never a
turn's word for it), only inside one tree, and never for a sender the target's workspace has blocked. The
enqueue, the claim and every later read ask again from today's rows, so moving either agent out of the tree,
blocking the sender or dropping the line closes it.
"""
from __future__ import annotations

import uuid

from apps.contacts.models import Contact
from apps.workspaces import role_cap
from apps.workspaces import services as wsvc


def asking_agent(user):
    """The agent whose own canopy login `user` is, or None for a person."""
    return getattr(user, "agent_identity", None) if getattr(user, "is_authenticated", False) else None


def same_tree(a, b) -> bool:
    """Whether two agents' workspaces sit in one organisation."""
    roots = wsvc.tree_roots({a.workspace_id, b.workspace_id})
    return roots[a.workspace_id] == roots[b.workspace_id]


def known_sender(user, agent) -> bool:
    """Whether `user` is another agent's own login that `agent` knows only as a sender: in the same tree, with no
    role in `agent`'s workspace (a member is graded as a member), in no lowered role, and not blocked there."""
    asking = asking_agent(user)
    if asking is None or agent is None or asking.pk == agent.pk or role_cap.cap_of(user):
        return False
    if not user.is_active or not (user.email or "").strip():
        return False
    if agent.workspace.is_team:
        return False  # a team's agents answer the team: no sender from outside it is known
    if not same_tree(asking, agent) or wsvc.is_member(user, agent.workspace_id, include_guests=True):
        return False
    return not Contact.objects.filter(workspace_id=agent.workspace_id, email__iexact=user.email.strip(),
                                      blocked_at__isnull=False).exists()


def task_of(turn, agent):
    """The agent task (`apps.agent_tasks.models.AgentTask`) `turn` holds for `agent`, or None: the row canopy wrote,
    for this very agent. A turn whose `origin_ref` names somebody else's task holds none."""
    ref = turn.origin_ref if turn is not None and isinstance(turn.origin_ref, dict) else {}
    if not ref.get("agent_task") or agent is None:
        return None
    try:
        task_id = uuid.UUID(str(ref["agent_task"]))
    except ValueError:
        return None
    from apps.agent_tasks.models import AgentTask  # noqa: PLC0415 — agent_tasks imports the agents app

    return AgentTask.objects.filter(pk=task_id, agent_id=agent.pk).first()


def asked_by_sender(turn, agent) -> bool:
    """Whether `turn` is an agent task asked by an agent `agent` knows only as a sender (`known_sender`), and asked by
    the login that created the task."""
    task = task_of(turn, agent)
    return (task is not None and turn.initiator_user_id is not None
            and task.created_by_id == turn.initiator_user_id and known_sender(turn.initiator_user, agent))


def may_ask(user, agent, *, verified: bool) -> bool:
    """Whether the agent signed in as `user` may create a task for `agent` without being a member of its workspace:
    THE rule's answer for its verified mail."""
    from . import turn_context  # noqa: PLC0415 — turn_context reads this module

    if not verified or not known_sender(user, agent):
        return False
    asker = turn_context.Asker(who=user, verified=True, known_sender=True)
    return not turn_context.resolve_turn_context(turn_context.sc.empty(channel="api"), asker, agent).refused
