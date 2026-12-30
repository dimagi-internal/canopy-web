"""The graph's storage boundary. Everything above it (projection, reads, the API) speaks these types; only a
`GraphStore` knows how facts are kept. `postgres.PostgresGraphStore` is the one in use; a graph database would be
another implementation of the same protocol, with no change above it.

Who may read a fact is decided ABOVE the store, by core Brain's rules, and handed down as a `Visibility`: the store
filters by it and never widens it. A store that cannot evaluate a `Visibility` must refuse, not return more."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class Ref:
    """A thing by its identity, before or without a stored row."""

    type: str
    key: str
    namespace: str = "canopy"
    name: str = ""


@dataclass(frozen=True)
class Evidence:
    """Why a fact is believed: `kind` output (a Brain output's pk), project (an AgentProject pk), workspace (a slug) or
    hcp_entry (one version of a person's HCP entry, a PersonFact pk)."""

    kind: str
    ref: Any


@dataclass(frozen=True)
class Desired:
    """A fact as its origin states it now. `reconcile` makes the stored facts of that origin say exactly these."""

    subject: Ref
    predicate: str
    evidence: tuple[Evidence, ...]
    valid_from: dt.datetime
    object: Ref | None = None
    value: dict = field(default_factory=dict)
    valid_to: dt.datetime | None = None
    confidence: float | None = None
    verification: str = "unverified"
    state: str = "active"
    #: How it was made, in HCP's words (`declarationType`): declared by its subject, inferred by a model, attested by
    #: a record or someone else.
    basis: str = "inferred"


@dataclass(frozen=True)
class Entity:
    id: int
    type: str
    key: str
    namespace: str
    name: str
    merged_into: int | None


@dataclass(frozen=True)
class Fact:
    id: int
    workspace: str
    namespace: str
    subject: int
    predicate: str
    object: int | None
    value: dict
    confidence: float | None
    verification: str
    valid_from: dt.datetime
    valid_to: dt.datetime | None
    recorded_at: dt.datetime
    superseded_at: dt.datetime | None
    evidence: tuple[Evidence, ...]
    basis: str = "inferred"

    @property
    def cite(self) -> str:
        """How an answer names this fact, so a reader can check it (`knowledge_about` with the fact's subject)."""
        return f"fact:{self.id}"


@dataclass(frozen=True)
class Visibility:
    """What one reader may see, computed by core Brain (`knowledge.visibility.of`). `outputs` and `projects` are the
    pks the reader may read (a lazy queryset or a list); `workspaces` the slugs whose records and facts they may see;
    `namespaces` the namespaces open to them; `person` the reader's own Person pk, for what rests on their own HCP
    entries (None: none is shown)."""

    workspaces: frozenset[str]
    outputs: Any
    projects: Any
    namespaces: frozenset[str]
    person: int | None = None


def fingerprint(namespace: str, d: Desired, functional: bool) -> str:
    """A fact's identity, from its refs (so it is known before any row exists): namespace, subject, predicate, object,
    value, and for a predicate a thing has one of at a time (`vocabulary.FUNCTIONAL`) when it began."""
    def ref(r: Ref | None):
        return None if r is None else [r.namespace, r.type, r.key]

    raw = [namespace, ref(d.subject), d.predicate, ref(d.object), d.value,
           d.valid_from.isoformat() if functional else None]
    return hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode()).hexdigest()


def signature(fp: str, workspace: str, *, valid_from, valid_to, confidence, verification, state, evidence,
              basis: str = "inferred") -> tuple:
    """Everything a reconcile compares: two equal signatures mean nothing to write."""
    return (fp, workspace, valid_from.isoformat(), valid_to.isoformat() if valid_to else None, confidence,
            verification, state, basis, tuple(sorted((e.kind, str(e.ref)) for e in evidence)))


def signature_of(namespace: str, workspace: str, d: Desired, functional: bool) -> tuple:
    return signature(fingerprint(namespace, d, functional), workspace, valid_from=d.valid_from, valid_to=d.valid_to,
                     confidence=d.confidence, verification=d.verification, state=d.state, evidence=d.evidence,
                     basis=d.basis)


class GraphStore(Protocol):
    def reconcile(self, workspace: str, namespace: str, origin: str, desired: list[Desired], *,
                  now: dt.datetime) -> dict:
        """Make the current facts of `origin` say exactly `desired`; returns counts (added, closed, superseded)."""

    def signatures(self, origins=None) -> dict[str, set[tuple]]:
        """The current facts' `signature`s by origin (all origins, or those named): what a sync compares against."""

    def resolve(self, ref: Ref) -> int | None:
        """The id of the thing `ref` names, following merges; None if the graph has never seen it. Says nothing about
        whether a reader may see it: `entities` does."""

    def aliases(self, entity_id: int) -> set[int]:
        """The ids merged into `entity_id`, so a read about a thing also finds what was said under its other keys."""

    def merge(self, alias: Ref, into: Ref) -> None:
        """Say `alias` and `into` are one thing (entity resolution); reads follow `into`."""

    def unmerge(self, alias: Ref, *, origin: str) -> None:
        """Undo `merge`: `alias` is a thing of its own again, with what `origin` says of it."""

    def merges(self, types) -> set[tuple[Ref, Ref]]:
        """Every (alias, what it was merged into) among entities of `types`."""

    def entities(self, vis: Visibility, *, ids=None, q: str = "", types=None,
                 limit: int = 50) -> list[Entity]:
        """Entities reached by at least one fact `vis` may read (by id, or by key/name search)."""

    def facts(self, vis: Visibility, *, touching, predicates=None, as_of: dt.datetime | None = None,
              known_at: dt.datetime | None = None, limit: int = 500) -> list[Fact]:
        """Facts `vis` may read whose subject or object is in `touching` (entity ids). `as_of` is world time: what was
        true then, as canopy believes now (or at `known_at`). `known_at` is canopy's own time: what it believed then
        (recorded by then, not yet superseded). Neither: what is true now, as believed now."""

    def counts(self, vis: Visibility) -> dict:
        """Current facts `vis` may read, by predicate and by subject type."""
