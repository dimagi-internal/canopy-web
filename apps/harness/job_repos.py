"""Which GitHub repository a plain job's files come from: always one `owner/name`.

A person may type a bare name, which means a repository of the agent's OWN organisation (the owner
of the agent's GitHub repo), or `owner/name` for any other. What is stored, shown and handed to a
box is always the full name, so a job keeps its repository when its agent's moves, and no
organisation is anybody's default. Whether the repo can be read is decided on the box, by the
turn's own GitHub identity (`runner/ec2/cloud_runner.py::_job_fetch_archive`). A project's repo
is an `owner/name` too, which its box's owner says (`ProjectOptIn.repos`)."""
from __future__ import annotations

import re

#: The box applies the same two rules (`cloud_runner._REPO_OWNER`, `_REPO_NAME`).
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

SHAPE = ("a job's repo is a GitHub repo's name, or owner/name for another organisation's "
         "(letters, digits, '.', '-' and '_'), not a link")


class BadJobRepo(ValueError):
    """Not a repo a job can come from, in words the person setting it reads."""


def is_shape(repo: str) -> bool:
    """`name` or `owner/name`: no URL, no login, no `..`, and nothing with a `:` (`canopy:<id>`)."""
    owner, slash, name = repo.rpartition("/")
    return bool(NAME.fullmatch(name) and ".." not in name and not name.lower().endswith(".git")
                and (OWNER.fullmatch(owner) if slash else True))


def is_full_name(repo: str) -> bool:
    """`owner/name` and nothing else."""
    return "/" in repo and is_shape(repo)


def full_name(repo: str, agent) -> str:
    """`repo` as `owner/name`, a bare name read in `agent`'s own organisation. Raises BadJobRepo."""
    from apps.agents.credentials.delegations import agent_repo  # noqa: PLC0415 — agents reaches harness

    if not is_shape(repo):
        raise BadJobRepo(SHAPE)
    if "/" in repo:
        return repo
    owner = agent_repo(agent).partition("/")[0]
    if not owner:
        raise BadJobRepo(f"{agent.slug} has no GitHub repo of its own, so say whose repo this is: owner/{repo}")
    return f"{owner}/{repo}"
