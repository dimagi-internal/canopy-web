"""Who is told whose machine a session or a run is on.

Where a session runs is a member's fact only as "Canopy cloud" or "a person's
computer" (`Runner.location`). WHOSE computer (the runner owner's name) and
which login on it (the binding's macOS `user@host`) are operator machinery
(docs/ui-vocabulary.md, "Where a session runs"): served to someone who
operates the workspace (`perms.LOGS_READ`, admin and up, the server side of the
frontend's `useOperatorCheck`) or who owns that runner, and blank for every
other reader. The runner's own name stays: it is how a member's transfer, fork
and slash commands name the box, and Details shows it.
"""
from __future__ import annotations

from apps.workspaces import permissions as perms

#: The viewer's operator workspaces, read once per request and kept on the
#: request's user, so a page of rows asks the role table once, not per row.
_OPERATES_ATTR = "_whose_machine_operates"


def operator_slugs(user) -> set[str]:
    """The workspaces where `user` operates canopy (`perms.LOGS_READ`)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    slugs = getattr(user, _OPERATES_ATTR, None)
    if slugs is None:
        slugs = perms.slugs_with(user, perms.LOGS_READ)
        setattr(user, _OPERATES_ATTR, slugs)
    return slugs


def sees_whose(user, workspace_slug: str | None, runner) -> bool:
    """May `user` be told whose machine `runner` is, for a row in `workspace_slug`?
    Its owner, or an operator of that workspace."""
    if user is None or runner is None:
        return False
    if runner.owner_id is not None and runner.owner_id == getattr(user, "pk", None):
        return True
    return bool(workspace_slug) and workspace_slug in operator_slugs(user)
