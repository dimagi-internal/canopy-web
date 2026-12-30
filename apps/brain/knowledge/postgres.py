"""`GraphStore` on canopy-web's own Postgres: entities, facts and evidence are rows (`KnowledgeEntity`,
`KnowledgeAssertion`, `KnowledgeEvidence`), so consent, removal and permissions stay in one database with the sources
they rest on. A read is one query per hop (`read.neighborhood`), each served by the partial indexes on current facts;
visibility is an `EXISTS` over the evidence, evaluated in the same query."""
from __future__ import annotations

import datetime as dt

from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q

from ..models import KnowledgeAssertion, KnowledgeEntity, KnowledgeEvidence
from . import vocabulary as v
from .store import Desired, Entity, Evidence, Fact, Ref, Visibility, fingerprint, signature

_EVIDENCE_FIELD = {KnowledgeEvidence.OUTPUT: "output_id", KnowledgeEvidence.PROJECT: "project_id",
                   KnowledgeEvidence.WORKSPACE: "record_workspace_id", KnowledgeEvidence.HCP_ENTRY: "hcp_entry_id"}


def _entity(row: KnowledgeEntity) -> Entity:
    return Entity(row.pk, row.type, row.key, row.namespace, row.name, row.merged_into_id)


class PostgresGraphStore:
    # -- writing ------------------------------------------------------------------------------------------------
    def _resolve(self, ref: Ref) -> KnowledgeEntity:
        if ref.type not in v.ENTITY_TYPES:
            raise ValueError(f"unknown entity type {ref.type!r}")
        name = "" if ref.type in v.DERIVED else ref.name[:300]
        row = KnowledgeEntity.objects.filter(namespace=ref.namespace, type=ref.type, key=ref.key).first()
        if row is None:
            try:
                with transaction.atomic():
                    row = KnowledgeEntity.objects.create(namespace=ref.namespace, type=ref.type, key=ref.key[:500],
                                                         name=name)
            except IntegrityError:
                row = KnowledgeEntity.objects.get(namespace=ref.namespace, type=ref.type, key=ref.key)
        elif name and row.name != name:
            KnowledgeEntity.objects.filter(pk=row.pk).update(name=name)
        seen = set()
        while row.merged_into_id and row.pk not in seen:     # resolution: write to the thing, not the alias
            seen.add(row.pk)
            row = KnowledgeEntity.objects.get(pk=row.merged_into_id)
        return row

    def signatures(self, origins=None) -> dict[str, set[tuple]]:
        rows = KnowledgeAssertion.objects.filter(superseded_at__isnull=True).exclude(origin__endswith="#closed")
        if origins is not None:
            rows = rows.filter(origin__in=sorted(set(origins)))
        out: dict[str, set[tuple]] = {}
        for r in rows.prefetch_related("evidence"):
            ev = [Evidence(e.kind, getattr(e, _EVIDENCE_FIELD[e.kind])) for e in r.evidence.all()]
            out.setdefault(r.origin, set()).add(signature(
                r.fingerprint, r.workspace_id, valid_from=r.valid_from, valid_to=r.valid_to, confidence=r.confidence,
                verification=r.verification, state=r.state, evidence=ev, basis=r.basis))
        return out

    def resolve(self, ref: Ref) -> int | None:
        row = KnowledgeEntity.objects.filter(namespace=ref.namespace, type=ref.type, key=ref.key).first()
        seen = set()
        while row is not None and row.merged_into_id and row.pk not in seen:
            seen.add(row.pk)
            row = KnowledgeEntity.objects.filter(pk=row.merged_into_id).first()
        return row.pk if row else None

    def aliases(self, entity_id: int) -> set[int]:
        found, frontier = set(), {entity_id}
        while frontier:
            frontier = set(KnowledgeEntity.objects.filter(merged_into_id__in=frontier)
                           .values_list("pk", flat=True)) - found
            found |= frontier
        return found

    def merge(self, alias: Ref, into: Ref) -> None:
        a, b = self._resolve(alias), self._resolve(into)
        if a.pk != b.pk:
            KnowledgeEntity.objects.filter(pk=a.pk).update(merged_into=b)

    @transaction.atomic
    def unmerge(self, alias: Ref, *, origin: str) -> None:
        a = KnowledgeEntity.objects.filter(type=alias.type, key=alias.key, namespace=alias.namespace).first()
        if a is None or a.merged_into_id is None:
            return
        into = self._resolve(alias)
        KnowledgeEntity.objects.filter(pk=a.pk).update(merged_into=None)
        KnowledgeAssertion.objects.filter(origin=origin, subject=into, superseded_at__isnull=True).update(subject=a)

    def merges(self, types) -> set[tuple[Ref, Ref]]:
        rows = KnowledgeEntity.objects.filter(type__in=sorted(types), merged_into__isnull=False).values_list(
            "type", "key", "namespace", "merged_into__type", "merged_into__key", "merged_into__namespace")
        return {(Ref(t, k, namespace=ns), Ref(into_t, into_k, namespace=into_ns))
                for t, k, ns, into_t, into_k, into_ns in rows}

    @transaction.atomic
    def reconcile(self, workspace: str, namespace: str, origin: str, desired: list[Desired], *,
                  now: dt.datetime) -> dict:
        done = {"added": 0, "closed": 0, "superseded": 0, "kept": 0}
        current = {a.fingerprint: a for a in KnowledgeAssertion.objects.select_for_update()
                   .filter(origin=origin, superseded_at__isnull=True).prefetch_related("evidence")}
        wanted: dict[str, tuple[Desired, KnowledgeEntity, KnowledgeEntity | None]] = {}
        for d in desired:
            subject = self._resolve(d.subject)
            obj = self._resolve(d.object) if d.object is not None else None
            v.check(d.predicate, subject.type, obj.type if obj else None)
            wanted[fingerprint(namespace, d, d.predicate in v.FUNCTIONAL)] = (d, subject, obj)
        # What a thing has now, of a predicate it has one of at a time: an old value it no longer has ends there.
        functional_next = {(s.pk, d.predicate): d.valid_from for d, s, _ in wanted.values()
                           if d.predicate in v.FUNCTIONAL and d.valid_to is None}
        for fp, row in current.items():
            if fp in wanted:
                continue
            row.superseded_at = now
            row.save(update_fields=["superseded_at"])
            closes_at = functional_next.get((row.subject_id, row.predicate))
            if (closes_at is not None and row.valid_to is None and row.workspace_id == workspace
                    and row.valid_from < closes_at):
                # A change in the world, not a correction: what was true stays true for its time.
                self._copy(row, valid_to=closes_at, now=now)
                done["closed"] += 1
            else:
                done["superseded"] += 1
        for fp, (d, subject, obj) in wanted.items():
            row = current.get(fp)
            evidence = {(e.kind, e.ref) for e in d.evidence}
            if row is not None:
                same = (row.workspace_id == workspace and row.valid_from == d.valid_from
                        and row.valid_to == d.valid_to and row.confidence == d.confidence
                        and row.verification == d.verification and row.basis == d.basis
                        and {(e.kind, getattr(e, _EVIDENCE_FIELD[e.kind])) for e in row.evidence.all()} == evidence)
                if same:
                    if row.state != d.state:            # visibility hygiene, not a belief: kept in place
                        KnowledgeAssertion.objects.filter(pk=row.pk).update(state=d.state)
                    done["kept"] += 1
                    continue
                row.superseded_at = now
                row.save(update_fields=["superseded_at"])
                done["superseded"] += 1
            new = KnowledgeAssertion.objects.create(
                workspace_id=workspace, namespace=namespace, subject=subject, predicate=d.predicate, object=obj,
                value=d.value, confidence=d.confidence, verification=d.verification, state=d.state, basis=d.basis,
                valid_from=d.valid_from, valid_to=d.valid_to, recorded_at=now, origin=origin, fingerprint=fp)
            self._evidence(new, d.evidence)
            done["added"] += 1
        return done

    def _copy(self, row: KnowledgeAssertion, *, valid_to, now) -> None:
        ev = [Evidence(e.kind, getattr(e, _EVIDENCE_FIELD[e.kind])) for e in row.evidence.all()]
        new = KnowledgeAssertion.objects.create(
            workspace_id=row.workspace_id, namespace=row.namespace, subject_id=row.subject_id,
            predicate=row.predicate, object_id=row.object_id, value=row.value, confidence=row.confidence,
            verification=row.verification, state=row.state, basis=row.basis, valid_from=row.valid_from,
            valid_to=valid_to,
            recorded_at=now, origin=f"{row.origin}#closed", fingerprint=row.fingerprint)
        self._evidence(new, ev)

    @staticmethod
    def _evidence(row: KnowledgeAssertion, evidence) -> None:
        KnowledgeEvidence.objects.bulk_create(
            [KnowledgeEvidence(assertion=row, kind=e.kind, **{_EVIDENCE_FIELD[e.kind]: e.ref}) for e in evidence])

    # -- reading ------------------------------------------------------------------------------------------------
    @staticmethod
    def _seen(vis: Visibility) -> Q:
        """The evidence `vis` may read: each kind by its own rule. An HCP entry only by its own person, and only while
        that version is live and served (not superseded, retracted or under a contradiction): withdrawal is at read,
        not at the next sync."""
        seen = (Q(kind=KnowledgeEvidence.OUTPUT, output_id__in=vis.outputs)
                | Q(kind=KnowledgeEvidence.PROJECT, project_id__in=vis.projects)
                | Q(kind=KnowledgeEvidence.WORKSPACE, record_workspace_id__in=sorted(vis.workspaces)))
        if vis.person is not None:
            seen |= Q(kind=KnowledgeEvidence.HCP_ENTRY, hcp_entry__person_id=vis.person,
                      hcp_entry__superseded_at__isnull=True, hcp_entry__retracted_at__isnull=True,
                      hcp_entry__status="active")
        return seen

    def _readable(self, vis: Visibility):
        ev = KnowledgeEvidence.objects.filter(self._seen(vis), assertion=OuterRef("pk"))
        return KnowledgeAssertion.objects.filter(
            Exists(ev), workspace_id__in=sorted(vis.workspaces), namespace__in=sorted(vis.namespaces),
            state=KnowledgeAssertion.ACTIVE)

    @staticmethod
    def _at(qs, as_of=None, known_at=None):
        if known_at is None:
            qs = qs.filter(superseded_at__isnull=True)
        else:
            qs = qs.filter(Q(superseded_at__isnull=True) | Q(superseded_at__gt=known_at), recorded_at__lte=known_at)
        if as_of is None and known_at is None:
            return qs.filter(valid_to__isnull=True)
        when = as_of or known_at
        return qs.filter(Q(valid_to__isnull=True) | Q(valid_to__gt=when), valid_from__lte=when)

    def facts(self, vis: Visibility, *, touching, predicates=None, as_of=None, known_at=None,
              limit: int = 500) -> list[Fact]:
        ids = sorted(set(touching))
        if not ids:
            return []
        qs = self._at(self._readable(vis), as_of, known_at).filter(Q(subject_id__in=ids) | Q(object_id__in=ids))
        if predicates:
            qs = qs.filter(predicate__in=sorted(predicates))
        # Only the evidence this reader may see is named: a fact also held for a project they cannot read is shown
        # through the evidence they can.
        seen = Prefetch("evidence", queryset=KnowledgeEvidence.objects.filter(self._seen(vis)), to_attr="seen")
        rows = list(qs.order_by("-valid_from", "-pk").prefetch_related(seen)[:limit])
        return [self._fact(r) for r in rows]

    @staticmethod
    def _fact(r: KnowledgeAssertion) -> Fact:
        shown = [Evidence(e.kind, getattr(e, _EVIDENCE_FIELD[e.kind])) for e in r.seen]
        return Fact(r.pk, r.workspace_id, r.namespace, r.subject_id, r.predicate, r.object_id, r.value, r.confidence,
                    r.verification, r.valid_from, r.valid_to, r.recorded_at, r.superseded_at, tuple(shown), r.basis)

    def entities(self, vis: Visibility, *, ids=None, q: str = "", types=None,
                 limit: int = 50) -> list[Entity]:
        current = self._at(self._readable(vis))
        reached = KnowledgeEntity.objects.filter(
            Q(Exists(current.filter(subject_id=OuterRef("pk")))) | Q(Exists(current.filter(object_id=OuterRef("pk")))))
        if ids is not None:
            reached = reached.filter(pk__in=sorted(set(ids)))
        if types:
            reached = reached.filter(type__in=sorted(types))
        if q:
            reached = reached.filter(Q(key__icontains=q) | Q(name__icontains=q))
        return [_entity(e) for e in reached.order_by("type", "key")[:limit]]

    def counts(self, vis: Visibility) -> dict:
        current = self._at(self._readable(vis))
        return {"by_predicate": dict(current.values_list("predicate").annotate(n=Count("pk")).order_by()),
                "by_basis": dict(current.values_list("basis").annotate(n=Count("pk")).order_by()),
                "by_verification": dict(current.values_list("verification").annotate(n=Count("pk")).order_by()),
                "by_subject_type": dict(current.values_list("subject__type").annotate(n=Count("pk")).order_by()),
                "by_origin": self._by_origin(current),
                "facts": current.count()}

    @staticmethod
    def _by_origin(current) -> dict[str, int]:
        out: dict[str, int] = {}
        for origin, n in current.values_list("origin").annotate(n=Count("pk")).order_by():
            key = origin.split(":", 1)[0]
            out[key] = out.get(key, 0) + n
        return out
