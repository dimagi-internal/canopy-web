"""Run kinds whose runs another app's rule reads and writes.

An `AgentRun` is otherwise read by whoever may read its agent and written by its
agent's editors (`api.py`, `documents.py`). A kind that carries its own ACL (a
recipe run inherits its recipe's: a project's readers, an agent's access list)
registers that rule here from its `AppConfig.ready()`, and every route over
`AgentRun` asks it — so the generic run views keep working for those runs
without showing them to someone the owning app would not. This app imports
nobody to do it: the owner fills the registry, like `workspaces.departure`.

* `read_q(request)` — a `Q` over `AgentRun` of this kind's runs the caller may
  read, for lists (one query, never a per-row loop);
* `may_write(request, run)` — may the caller change this run (state, steps,
  gates, verdicts).

A run of a governed kind is never forked through the generic route: the copy
would be a plain run, readable by every reader of the agent (`api.fork_run`).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from django.db.models import Q


@dataclass(frozen=True)
class KindAccess:
    read_q: Callable[[object], Q]
    may_write: Callable[[object, object], bool]


_KINDS: dict[str, KindAccess] = {}


def register(kind: str, *, read_q: Callable[[object], Q], may_write: Callable[[object, object], bool]) -> None:
    """Let `kind`'s owning app decide who reads and writes its runs. Re-registering replaces."""
    _KINDS[kind] = KindAccess(read_q, may_write)


def governed() -> frozenset[str]:
    """The kinds another app's rule reads."""
    return frozenset(_KINDS)


def readable_q(request) -> Q:
    """`AgentRun` rows the caller may read as far as their kind's own rule goes:
    every run of an ungoverned kind, and the governed ones their rule admits.
    AND it with the agent's tenant scope, never instead of it."""
    q = ~Q(kind__in=list(_KINDS))
    for access in _KINDS.values():
        q |= access.read_q(request)
    return q


def may_read(request, run) -> bool:
    if run.kind not in _KINDS:
        return True
    from .models import AgentRun  # noqa: PLC0415 — models load after this registry

    return AgentRun.objects.filter(pk=run.pk).filter(_KINDS[run.kind].read_q(request)).exists()


def may_write(request, run) -> bool:
    access = _KINDS.get(run.kind)
    return access is None or access.may_write(request, run)
