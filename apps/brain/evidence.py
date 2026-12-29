"""What fixed a finding: the references a `done` carries (`BrainOutput.fix_refs`), so "done" can be checked.

A reference is a pull request or commit URL, a canopy task key, a regression test, or another https link; each is
stored as `{kind, url}` (`kind` one of `KINDS`; a task's `url` is its page). A test is given as
`test:<owner>/<repo>:<path>[::<test id>]` (`TEST_FORM`) and stored with a `url` to the file on the repo's default
branch, the test id after `#`: the test that failed before the fix and passes after it, the proof a fix holds
(`proven`). An agent marking a finding done must give at least
one (`AGENT_NEEDS_A_REF`, the status route), with how the fix works and what was tried (`proof`); a person may omit it. References are added to an already-done finding by
the same people (`add`, `POST /api/w/<ws>/brain/outputs/{id}/refs`), which is how a fix found later is recorded. They
only add: none is ever taken away, and a reference already there is not added twice."""
from __future__ import annotations

import re
from urllib.parse import quote

from apps.agents import work
from apps.workspaces import services as wsvc

PR, COMMIT, TASK, TEST, LINK = "pr", "commit", "task", "test", "link"
KINDS = (PR, COMMIT, TASK, TEST, LINK)
#: The most references a finding keeps.
MAX_REFS = 10
MAX_URL = 500
_PR = re.compile(r"^https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)(?:[/?#].*)?$")
_COMMIT = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/commit/[0-9a-f]{7,40}(?:[/?#].*)?$")
#: How a regression test is named: the repository, the file's path in it, and optionally the test in the file, whose
#: name may be a sentence (a frontend test's is).
TEST_FORM = "test:<owner>/<repo>:<path>[::<test id>]"
_TEST = re.compile(r"^test:(?P<repo>[\w.-]+/[\w.-]+):(?P<path>[\w.@+-]+(?:/[\w.@+-]+)*?)(?:::(?P<id>\S(?:[^\r\n]{0,198}\S)?))?$")
AGENT_NEEDS_A_REF = ("an agent marking a finding done says what fixed it: give at least one reference in `refs` "
                     "(a pull request or commit URL, a canopy task key, or a regression test as "
                     f"`{TEST_FORM}`)")


class RefRefusedError(ValueError):
    """A reference that cannot be stored (a 422 at the route), with why."""


def kind_of(url: str) -> str:
    if _PR.match(url):
        return PR
    if _COMMIT.match(url):
        return COMMIT
    return LINK


def pull_request(url: str) -> tuple[str, str] | None:
    """(owner/repo, number) of a pull request's address, or None when it is not one."""
    m = _PR.match(url)
    return (m["repo"], m["number"]) if m is not None and ".." not in m["repo"] else None


def test_ref(ref: str) -> dict:
    """A regression test named as `TEST_FORM`, as a stored reference; RefRefusedError if it is not one."""
    m = _TEST.match(ref) if len(ref) <= MAX_URL else None
    if m is None or ".." in m["path"].split("/"):
        raise RefRefusedError(f"a test is named {TEST_FORM}, not {ref[:80]!r}")
    tail = f"#{quote(m['id'], safe='')}" if m["id"] else ""
    return {"kind": TEST, "url": f"https://github.com/{m['repo']}/blob/HEAD/{m['path']}{tail}"}


def proven(refs) -> int:
    """How many of `refs` (stored references) are regression tests."""
    return sum(1 for r in (refs if isinstance(refs, list) else []) if isinstance(r, dict) and r.get("kind") == TEST)


def normalize(items, *, user) -> list[dict]:
    """`items` (each a URL, a task key or a test, as given) as stored references, in order and without repeats. A task
    key must name a task in a workspace `user` is a member of. Raises RefRefusedError."""
    out: list[dict] = []
    for raw in items or []:
        ref = str(raw or "").strip()
        if not ref:
            continue
        if ref.startswith("test:"):
            row = test_ref(ref)
        elif work.looks_like_key(ref):
            task = work.task_by_key(ref)
            if task is None or not wsvc.is_member(user, task.workspace_id):
                raise RefRefusedError(f"no task {ref.upper()} you can see")
            row = {"kind": TASK, "url": f"/w/{task.workspace_id}/tasks/{task.key}"}
        elif ref.startswith("https://") and len(ref) <= MAX_URL and not re.search(r"\s", ref):
            row = {"kind": kind_of(ref), "url": ref}
        else:
            raise RefRefusedError(f"a reference is an https URL, a canopy task key or a test ({TEST_FORM}), "
                                  f"not {ref[:80]!r}")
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
