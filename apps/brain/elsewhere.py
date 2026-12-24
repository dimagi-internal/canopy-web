"""Is a session about ANOTHER organisation's things? Then the organisation it was held in does not learn from it.

A person in two organisations (work and a family, two companies) may ask one's agent about the other's app or project.
Consent is judged by the workspace a session was HELD in, so without this rule the first organisation's learners and
coaches would read the second's affairs. The sign is a fact, never a guess: the session's recorded activity
(`Session.activity["canopy"]`) names an app, project or task of a workspace under another root. Reading one counts:
its content is then in the conversation.

Kept on the source (`BrainSource.elsewhere`), set whenever the session's activity folds (`signals`) or its source is
refreshed (`sources.refresh`), so the SQL of `eligibility.eligible_sources` and of the session ACL's learning legs
(`canopy_sessions.access.removed_from_learning`) ask one indexed fact. It closes later reads; it withdraws nothing
already learned (`cascade` does not ask it), since a session may touch another organisation long after it was read.
The person's own reading, and that of the people who run the agent, are untouched."""
from __future__ import annotations

from apps.agents.models import AgentTask
from apps.workspaces.tree import current as current_tree

from .models import BrainSource


def _root(tree, slug: str) -> str:
    seen = set()
    while tree.parent.get(slug) and slug not in seen:
        seen.add(slug)
        slug = tree.parent[slug]
    return slug


def is_elsewhere(session) -> bool:
    """Does `session`'s recorded activity name something of a workspace outside its own organisation? A name canopy has
    no workspace for says nothing."""
    acts = (session.activity or {}).get("canopy") or {}
    named = {ref.partition("/")[0] for kind in ("apps", "projects") for ref in (acts.get(kind) or {}) if "/" in ref}
    if acts.get("tasks"):
        named |= set(AgentTask.objects.filter(key__in=list(acts["tasks"])).values_list("workspace_id", flat=True))
    named -= {session.workspace_id, None}
    if not named:
        return False
    tree = current_tree()
    home = _root(tree, session.workspace_id)
    return any(slug in tree and _root(tree, slug) != home for slug in named)


def note(session) -> None:
    """The session's activity changed: keep its source's `elsewhere` true to it, at once (association is debounced)."""
    away = is_elsewhere(session)
    BrainSource.objects.filter(kind=BrainSource.SESSION, ref=str(session.pk)).exclude(elsewhere=away).update(
        elsewhere=away)
