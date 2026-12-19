"""What fixed a finding: the references a `done` carries (`BrainOutput.fix_refs`), so "done" can be checked.

A reference is a pull request or commit URL, a canopy task key, or another https link; each is stored as
`{kind, url}` (`kind` one of `KINDS`; a task's `url` is its page). An agent marking a finding done must give at least
one (`AGENT_NEEDS_A_REF`, the status route); a person may omit it. References are added to an already-done finding by
the same people (`add`, `POST /api/w/<ws>/brain/outputs/{id}/refs`), which is how a fix found later is recorded. They
only add: none is ever taken away, and a reference already there is not added twice."""
from __future__ import annotations

import re

from apps.agents import work
from apps.workspaces import services as wsvc

PR, COMMIT, TASK, LINK = "pr", "commit", "task", "link"
KINDS = (PR, COMMIT, TASK, LINK)
#: The most references a finding keeps.
MAX_REFS = 10
MAX_URL = 500
_PR = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+(?:[/?#].*)?$")
_COMMIT = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/commit/[0-9a-f]{7,40}(?:[/?#].*)?$")
AGENT_NEEDS_A_REF = ("an agent marking a finding done says what fixed it: give at least one reference in `refs` "
                     "(a pull request or commit URL, or a canopy task key)")


class RefRefusedError(ValueError):
    """A reference that cannot be stored (a 422 at the route), with why."""


def kind_of(url: str) -> str:
    if _PR.match(url):
        return PR
    if _COMMIT.match(url):
        return COMMIT
    return LINK


def normalize(items, *, user) -> list[dict]:
    """`items` (each a URL or a task key, as given) as stored references, in order and without repeats. A task key
    must name a task in a workspace `user` is a member of. Raises RefRefusedError."""
    out: list[dict] = []
    for raw in items or []:
        ref = str(raw or "").strip()
        if not ref:
            continue
        if work.looks_like_key(ref):
            task = work.task_by_key(ref)
            if task is None or not wsvc.is_member(user, task.workspace_id):
                raise RefRefusedError(f"no task {ref.upper()} you can see")
            row = {"kind": TASK, "url": f"/w/{task.workspace_id}/tasks/{task.key}"}
        elif ref.startswith("https://") and len(ref) <= MAX_URL and not re.search(r"\s", ref):
            row = {"kind": kind_of(ref), "url": ref}
        else:
            raise RefRefusedError(f"a reference is an https URL or a canopy task key, not {ref[:80]!r}")
        if row not in out:
            out.append(row)
    return out


def merged(have, new: list[dict]) -> list[dict]:
    """`have` with `new` added after it, without repeats; RefRefusedError past `MAX_REFS`."""
    rows = [r for r in (have if isinstance(have, list) else []) if isinstance(r, dict)]
    rows += [r for r in new if r not in rows]
    if len(rows) > MAX_REFS:
        raise RefRefusedError(f"a finding keeps at most {MAX_REFS} references")
    return rows
