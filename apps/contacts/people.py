"""The fleet brain: what agents know about a person, and who read it.

The design calls:

* Q1 — a person's private conversation with an agent may feed FACTS other agents
  read, work-context kinds only. Raw conversations stay exactly as private as
  before; `conversations()` below is the one new read of turn content, and it is
  limited to the turns ONE agent had with the person, for that agent alone.
* Q2 — v1 serves facts only inside the workspace they were written in.
* Q3 — facts are recorded IN the session that learned them, by the agent (HCP
  `addPreference`); canopy-web makes no model calls.
* Q5 — members AND contacts, keyed on `Person` (`services.person_for`).

Every rule a caller could get subtly wrong lives here as a function, so the
REST routes, the envelope and the page all apply the same one.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from . import address_proof
from .models import Contact, Person, PersonAccess, PersonAddress, PersonFact

logger = logging.getLogger(__name__)

#: Most entries the turn-start recall puts in the envelope (HCP `maxEntries`;
#: the protocol ceiling is 20). Small on purpose: the agent recalls more itself.
ENVELOPE_FACTS = 8
#: The page a person reads everything held about them on (a web path).
SEE_ALL = "/people/me/"
#: A conversation's prompt is cut here in `conversations()`.
PROMPT_MAX = 4000


class FactError(ValueError):
    """A fact the rules do not allow. The message is safe to show the caller."""


# --- who a person is ---------------------------------------------------------------


def initiator_person(turn) -> Person | None:
    """The human behind a turn, or None when the asker is not a human.

    A canopy USER (including a member resolved from an aligned email, which
    carries a contact too — the account wins, it is who the turn acts for), or a
    CONTACT. canopy itself, another agent and an unidentified asker have none.
    """
    from apps.harness import initiator as who

    from . import services

    kind = turn.initiator_kind
    if kind == who.USER and turn.initiator_user_id:
        if not is_human_account(turn.initiator_user):
            return None
        return services.person_for(user=turn.initiator_user)
    if kind == who.CONTACT and turn.initiator_contact_id:
        return services.person_for(contact=turn.initiator_contact)
    return None


def is_human_account(user) -> bool:
    """A canopy account a PERSON is behind — not an agent's own login (another
    agent dispatching work arrives as one), which has nothing to remember."""
    return user is not None and agent_of_login(user) is None


def display_name(person: Person) -> str:
    user = person.user if person.user_id else None
    if user is not None:
        full = (user.get_full_name() or "").strip()
        if full:
            return full
    name = (Contact.objects.filter(person=person).exclude(display_name="")
            .order_by("-last_seen_at").values_list("display_name", flat=True).first())
    if name:
        return name
    if user is not None and user.email:
        return user.email
    return person.email or f"person-{person.pk}"


def email_of(person: Person) -> str:
    if person.email:
        return person.email
    if person.user_id and person.user.email:
        return person.user.email.lower()
    return (Contact.objects.filter(person=person).exclude(email="")
            .order_by("-last_seen_at").values_list("email", flat=True).first()) or ""


def by_email(address: str) -> Person | None:
    """The person an address names, without creating one."""
    from . import services

    address = services._normalize(address)
    if not address:
        return None
    # The account first: a confirmed second address may also have a correspondent
    # row, from mail sent before it was confirmed.
    user = services.user_for_verified_email(address)
    if user is not None:
        holder = Person.objects.filter(user=user).first()
        if holder is not None:
            return holder
    return Person.objects.filter(issuer="", signer="", email=address).first()


def known_in(person: Person, workspace_slug: str) -> bool:
    """Is this person someone `workspace_slug` deals with?

    The gate under every per-person read: a member of workspace A must not be
    able to learn, by guessing ids or addresses, that canopy knows someone only
    workspace B deals with. Known = a member there, a contact there, someone a
    turn there was initiated by, or already the subject of a fact there.
    """
    from apps.harness.models import Turn
    from apps.workspaces import services as wsvc

    if not workspace_slug:
        return False
    if person.user_id and wsvc.is_member(person.user, workspace_slug):
        return True
    if Contact.objects.filter(person=person, workspace_id=workspace_slug).exists():
        return True
    if PersonFact.objects.filter(person=person, workspace_id=workspace_slug).exists():
        return True
    return Turn.objects.filter(_initiated_by(person)).filter(
        Q(agent__workspace_id=workspace_slug) | Q(chat_session__workspace_id=workspace_slug)
    ).exists()


def _initiated_by(person: Person) -> Q:
    q = Q(initiator_contact__person=person)
    if person.user_id:
        q |= Q(initiator_user_id=person.user_id, initiator_kind="user")
    return q


# --- facts -------------------------------------------------------------------------


def live_facts(person: Person, workspace_slug: str | None = None, *, for_agent: bool = False):
    """Live facts — neither superseded nor retracted — corrections FIRST (they
    must always be honoured), then newest.

    `for_agent` narrows to what HCP lets an agent see (`hcp.servable`): never a
    conflicted, deprecated or expired entry. The person's own view keeps them —
    a quarantined inference is exactly what they need to see to resolve it."""
    from . import hcp

    qs = PersonFact.objects.filter(person=person, superseded_at__isnull=True,
                                   retracted_at__isnull=True)
    if for_agent:
        qs = hcp.servable(qs)
    if workspace_slug is not None:
        qs = qs.filter(workspace_id=workspace_slug)
    return (qs.select_related("project", "workspace")
            .annotate(_correction_first=Case(When(kind=PersonFact.CORRECTION, then=Value(0)),
                                             default=Value(1), output_field=IntegerField()))
            .order_by("_correction_first", "-created_at", "-pk"))


def fact_dict(fact: PersonFact) -> dict:
    project = None
    if fact.project_id and not fact.project.is_personal:
        # `title` is the contract's word for the project's `name`.
        project = {"id": fact.project_id, "title": fact.project.name,
                   "ext_id": fact.project.ext_id}
    return {
        "id": fact.pk,
        "kind": fact.kind,
        "statement": fact.statement,
        "basis": fact.basis,
        "project": project,
        "instance_ref": fact.instance_ref,
        "created_at": fact.created_at.isoformat() if fact.created_at else None,
        # HCP v1 (apps/contacts/hcp/), additive.
        "entry_id": f"urn:uuid:{fact.entry_id}",
        "version": fact.version,
        "category": fact.category,
        "dimension": fact.dimension or None,
        "confidence": fact.confidence or None,
        "status": fact.status,
    }


#: `record_fact`'s "not given": a new version keeps the superseded one's value.
_SAME = object()


def _written_by_the_person(person: Person, actor, by_user, by_agent) -> bool:
    """Is this write the subject's own (HCP v2 3.6 `authenticated`)? Their own canopy login, not
    an agent's and not another member's. The same rule migration 0031 applied to older rows."""
    return (actor is not None and actor.is_person and by_agent is None and by_user is not None
            and bool(person.user_id) and getattr(by_user, "pk", None) == person.user_id)


@transaction.atomic
def record_fact(*, person: Person, workspace, kind: str, statement: str,
                basis: str = PersonFact.DECLARED, by_user=None, by_agent=None,
                source_turn=None, project=None, instance_ref: str = "",
                supersedes: PersonFact | None = None,
                source_contact=None, category: str | None = None,
                dimension: str | None = None, confidence: str | None = None,
                provenance_source: str = "", expires_at=None, relationship: str = "",
                metadata: dict | None = None, user_verified: bool = False,
                provenance_site: dict | None = None,
                captured_by: str = "", reason: str = "", actor=None,
                status: str = PersonFact.ACTIVE, audit_event: str | None = None,
                audit_detail: str = "", check_conflicts: bool = True,
                permitted_purposes=_SAME, restricted_purposes=_SAME,
                extra_categories=_SAME, basis_detail=_SAME,
                v2_conflicts: bool = False) -> PersonFact:
    """Append a fact — one VERSION of an HCP entry.

    Without `supersedes` it starts a new entry (version 1). With it, the new row
    is the NEXT VERSION of that entry: same `entry_id`, `version` + 1, and the
    old row stops being current. Either way the write is audited on the
    person's log and conflict-checked (HCP 2.6), on every path — the REST and
    MCP routes, `canopy people remember`, a mirrored contact note.

    Raises FactError for an unknown kind or basis, an empty or over-long
    statement, a project from another workspace, a category canopy does not
    hold, a confidence that does not match the basis, or a superseded fact
    that is not this person's in this workspace.

    A new version keeps what the old one carried unless the caller says otherwise:
    its other categories, its basis, what its writer permitted and the person's
    narrowing of that. A revision never drops a category (which a standing rule
    may deny on) or a narrowing the person set.

    `v2_conflicts`: the write came through the v2 binding, so a conflict is decided
    by standing (an agent's "the person said it" has none until confirmed). Every
    other caller keeps v1's rule: a declared entry outranks an inference.
    """
    from . import hcp

    # Before anything else: nothing from a zero-data-retention session is ever written
    # here (hcp.refuse_if_sensitive). Every write path — REST, MCP, CLI, the notes mirror —
    # comes through this function, which is why the check lives here and only here.
    hcp.refuse_if_sensitive(source_turn=source_turn, by_agent=by_agent)
    kind = (kind or "").strip()
    if kind not in PersonFact.KINDS:
        raise FactError(f"unknown kind {kind!r}; one of {sorted(PersonFact.KINDS)}")
    basis = (basis or PersonFact.DECLARED).strip()
    if basis not in PersonFact.BASES:
        raise FactError(f"unknown basis {basis!r}; one of {sorted(PersonFact.BASES)}")
    statement = " ".join((statement or "").split())
    if not statement:
        raise FactError("a fact needs a statement")
    if len(statement) > PersonFact.STATEMENT_MAX:
        raise FactError(f"a statement is one sentence, at most {PersonFact.STATEMENT_MAX} characters")
    ws_id = workspace.pk if workspace is not None else None
    if project is not None and (ws_id is None or project.workspace_id != ws_id):
        raise FactError("that project belongs to another workspace")
    category = (category or "").strip() or (supersedes.category if supersedes is not None
                                             else hcp.KIND_CATEGORY[kind])
    if not hcp.valid_category(category):
        raise FactError(f"category {category!r} is not one canopy holds")
    confidence = (confidence or "").strip().lower()
    if basis == PersonFact.INFERRED and not confidence:
        confidence = "medium"     # the pre-HCP callers never said; HCP callers must
    if basis == PersonFact.INFERRED and confidence not in PersonFact.CONFIDENCES:
        raise FactError("confidence is high, medium or low")
    if basis != PersonFact.INFERRED:
        confidence = ""
    entry_id, version, old = uuid.uuid4(), 1, None
    if supersedes is not None:
        old = PersonFact.objects.select_for_update().filter(pk=supersedes.pk).first()
        if old is None or old.person_id != person.pk or old.workspace_id != ws_id:
            raise FactError("a fact can only supersede a fact about the same person in the same workspace")
        if not old.is_live:
            raise FactError("that fact is no longer live")
        entry_id, version = old.entry_id, old.version + 1

    def kept(given, field, empty):
        if given is not _SAME:
            return given
        return getattr(old, field) if old is not None else empty          # as the row stands now

    permitted_purposes = kept(permitted_purposes, "permitted_purposes", None)
    restricted_purposes = kept(restricted_purposes, "restricted_purposes", None)
    extra_categories = [c for c in (kept(extra_categories, "extra_categories", None) or []) if c != category]
    basis_detail = dict(kept(basis_detail, "basis_detail", None) or {})
    if actor is None:
        actor = (hcp.agent_actor(by_agent) if by_agent is not None
                 else hcp.user_actor(by_user) if getattr(by_user, "is_authenticated", False)
                 else hcp.SYSTEM)
    if supersedes is not None:
        # The old row stops being current BEFORE the new one exists, so the
        # (entry_id, version) history never has two current rows.
        PersonFact.objects.filter(pk=supersedes.pk).update(superseded_at=timezone.now(),
                                                           embedding=None, embedding_model="")
    fact = PersonFact.objects.create(
        person=person, workspace=workspace, kind=kind, statement=statement, basis=basis,
        project=project, instance_ref=(instance_ref or "").strip()[:300],
        source_turn=source_turn,
        asserted_by_user=None if by_agent is not None else by_user,
        asserted_by_agent=by_agent, supersedes=supersedes, source_contact=source_contact,
        entry_id=entry_id, version=version, category=category,
        dimension=hcp.normalize_dimension(dimension), confidence=confidence, status=status,
        provenance_source=(provenance_source or "")[:200], expires_at=expires_at,
        # The site an agent was reached through when it recorded this (canopy's
        # provenance extension); a version written outside a turn keeps its own.
        provenance_site=(provenance_site if provenance_site is not None
                         else hcp.site_of(source_turn) if source_turn is not None
                         else dict(supersedes.provenance_site or {}) if supersedes is not None
                         else {}),
        relationship=(relationship or "")[:80], metadata=dict(metadata or {}),
        user_verified=bool(user_verified), captured_by=(captured_by or actor.id)[:200],
        reason=(reason or "")[:300],
        permitted_purposes=permitted_purposes, restricted_purposes=restricted_purposes,
        extra_categories=extra_categories, basis_detail=basis_detail,
        # 3.6: authenticated only when the person made the write themself (their own login,
        # as migration 0031 decided for older rows); an agent's claim that the person said it
        # is not (3.7), and neither is another member's. Never taken from a request.
        assurance=(PersonFact.AUTHENTICATED if _written_by_the_person(person, actor, by_user, by_agent)
                   else PersonFact.UNVERIFIED),
    )
    event = audit_event or ("preference.updated" if supersedes is not None else "preference.created")
    hcp.audit(person, event, actor=actor, entry=fact, turn=source_turn,
              detail=audit_detail or (f"version {version}" + (f"; {reason}" if reason else "")))
    if check_conflicts:
        if supersedes is not None:
            hcp.reevaluate(fact, actor=actor)               # a revision may end a conflict (15.3)
        hcp.detect_conflicts(fact, actor=actor, v2=v2_conflicts)
    from . import embeddings

    if embeddings.enabled():
        # After commit, so a slow or failed embedding call never fails the write; a
        # missed vector is filled by the next search that meets the entry.
        transaction.on_commit(lambda: embeddings.fill([fact]))
    if project is not None:
        # Any fact filed against a project makes its subject a participant (v1.1).
        from apps.agents import participants

        participants.on_fact(fact)
    return fact


def may_retract(user, fact: PersonFact) -> bool:
    """The person themself, an admin of the fact's workspace, or whoever asserted
    it (the user, or the asserting agent's own login)."""
    from apps.workspaces import permissions as perms

    if not getattr(user, "is_authenticated", False):
        return False
    person = fact.person
    if person.user_id and person.user_id == user.pk:
        return True
    if fact.asserted_by_user_id and fact.asserted_by_user_id == user.pk:
        return True
    if fact.asserted_by_agent_id and fact.asserted_by_agent.is_own_login(user):
        return True
    return perms.can(user, fact.workspace_id, perms.MEMBERS_MANAGE)


def retract(fact: PersonFact, *, by, actor=None, reason: str = "") -> PersonFact:
    """Soft-delete (HCP `deletePreference`, hardDelete false): the entry's
    status becomes `deleted`. It is still held — the person still sees it and
    an export still carries it — but no agent is ever served it again."""
    from . import hcp

    if fact.retracted_at is None:
        updated = PersonFact.objects.filter(pk=fact.pk, retracted_at__isnull=True).update(
            retracted_at=timezone.now(), status=PersonFact.DELETED,
            embedding=None, embedding_model="",
            retracted_by=by if getattr(by, "is_authenticated", False) else None)
        fact.refresh_from_db()
        if updated:
            if actor is None:
                agent = agent_of_login(by)
                actor = (hcp.agent_actor(agent) if agent is not None
                         else hcp.user_actor(by) if getattr(by, "is_authenticated", False)
                         else hcp.SYSTEM)
            hcp.audit(fact.person, "preference.deleted", actor=actor, entry=fact, detail=reason)
    return fact


# --- more ways to reach a person (PersonAddress) ------------------------------------


class AddressError(ValueError):
    """A contact method that cannot be stored; the message says why."""


LABEL_MAX = 40
_PHONE_CHARS = set("0123456789+-(). ")


def may_edit_addresses(user, person: Person) -> bool:
    """Only the person themself — their contact details are their own, like
    their name. Never a workspace admin, never an agent's login."""
    return (getattr(user, "is_authenticated", False) and agent_of_login(user) is None
            and bool(person.user_id) and person.user_id == user.pk)


def add_address(*, person: Person, kind: str, label: str, value: str) -> PersonAddress:
    """Store one labelled email or phone for `person`. Adding the same kind and
    value again relabels it rather than duplicating it."""
    kind = (kind or "").strip().lower()
    label = " ".join((label or "").split()).lower()
    value = (value or "").strip()
    if kind not in (PersonAddress.EMAIL, PersonAddress.PHONE):
        raise AddressError("kind is email or phone")
    if not label or len(label) > LABEL_MAX:
        raise AddressError(f"label is 1–{LABEL_MAX} characters (work, personal …)")
    if kind == PersonAddress.EMAIL:
        value = value.lower()
        try:
            validate_email(value)
        except ValidationError:
            raise AddressError("value is not an email address") from None
        if value == (person.user.email or "").strip().lower():
            raise AddressError("that is the address you sign in with; it is already yours")
        if address_proof.is_an_agents(value):
            raise AddressError("that address belongs to an agent")
    elif not value or set(value) - _PHONE_CHARS or sum(c.isdecimal() for c in value) < 5:
        raise AddressError("value is not a phone number")
    row, _ = PersonAddress.objects.update_or_create(
        person=person, kind=kind, value=value, defaults={"label": label})
    return row


def addresses_of(person: Person):
    return PersonAddress.objects.filter(person=person)


def address_dict(row: PersonAddress) -> dict:
    return {"id": row.pk, "kind": row.kind, "label": row.label, "value": row.value,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "confirmed": row.confirmed_at is not None}


# --- reads, logged -----------------------------------------------------------------


def log_access(person: Person, *, via: str, workspace_slug: str | None = None,
               reader_user=None, reader_agent=None, turn=None, had_context: bool = False) -> None:
    """Record a read. Never raises: a read is never worth a failed request."""
    try:
        PersonAccess.objects.create(
            person=person, workspace_id=workspace_slug or None, via=via, turn=turn,
            had_context=had_context,
            reader_user=reader_user if getattr(reader_user, "is_authenticated", False) else None,
            reader_agent=reader_agent)
    except Exception:  # noqa: BLE001
        logger.exception("people: could not log a read of person %s", person.pk)


def agent_of_login(user):
    """The agent whose own canopy login `user` is (`Agent.user`), or None."""
    return getattr(user, "agent_identity", None) if user is not None else None


#: What the turn-start recall says it is for (HCP: every read states a purpose).
ENVELOPE_PURPOSE = "answer this person's turn: context about who is asking"


def envelope_block(turn, *, agent, workspace_slug: str | None, reader_user=None) -> dict | None:
    """The envelope v3 `person` block, and one `PersonAccess(via=envelope)`.

    None when the asker is not a human. Facts are those of the turn's agent's
    workspace only (Q2).

    **HCP recall.** The block is not "the person's profile": it is ONE
    `searchPreferences` the control plane runs for the agent at turn start —
    under the grant for this client (agent, channel, host), with the turn's own
    message as the query — so the agent starts with the few entries relevant to
    what was asked (at most `ENVELOPE_FACTS`, never padded) and recalls more
    mid-turn with the `hcp_searchPreferences` tool.
    """
    from . import hcp

    person = initiator_person(turn)
    if person is None:
        return None
    session = hcp.session_of(turn)
    state = hcp.memory_state(person, session)
    # A sensitive conversation (or a turn on a sensitive-data box, or descended from
    # one) neither learns nor recalls: no search runs, so its words are not kept as one.
    record, use = (state["record"]["effective"], state["use"]["effective"]) \
        if not hcp.is_sensitive_turn(turn) else (False, False)
    # Granted to THIS agent (a grant only the person gives, in a session — nothing is
    # presumed). Access = the switch AND the grant; a switch on without a grant means
    # the person is asked in the session's UI, never by the agent.
    has = (hcp.granted(person, agent, session) if agent is not None
           else {f: False for f in hcp.FEATURES})
    # Effective for THIS turn's session, what the person makes available at all, and
    # what this agent has been granted — so the hook can tell "off in this session",
    # "not available" and "not granted to this agent yet" apart.
    switches = {"record": record and has["record"], "use": use and has["use"],
                "available": {f: state[f]["available"] for f in hcp.FEATURES},
                "session": session is not None,
                "agent": agent.slug if agent is not None else None,
                "granted": has,
                # On for this session but not yet granted to this agent: the UI offers it.
                "awaiting_grant": [f for f in hcp.FEATURES if state[f]["effective"] and not has[f]]}
    read_grant = write_grant = None
    facts = []
    if workspace_slug and agent is not None:
        if use:
            read_grant = hcp.grant_for(person, agent=agent, session=session, action="read")
        if record:
            write_grant = hcp.grant_for(person, agent=agent, session=session, action="write")
        if read_grant is not None:
            # Everywhere the person let this agent reach (4.1.5.1), ranked together:
            # the best entries win wherever they live, and entries from the project
            # this turn is working in count for more.
            project = hcp.project_of(turn)
            slugs = sorted(hcp.reach_of(read_grant),
                           key=lambda s: (s != workspace_slug, s is None, s or ""))
            facts, _, _ = hcp.search(person, workspace_slugs=slugs, query=turn.prompt or "",
                                     categories=hcp.rules.permitted(read_grant, hcp.categories_for(read_grant, "read")),
                                     purpose=ENVELOPE_PURPOSE, max_entries=ENVELOPE_FACTS,
                                     grant=read_grant, actor=hcp.agent_actor(agent), turn=turn,
                                     project_id=project.pk if project is not None else None)
    if read_grant is not None:
        # "Did the brain have anything to say", recorded NOW, for the coverage
        # metric (`apps/contacts/coverage.py`). Only a read is logged: without use
        # (switch AND grant) nothing about them was read.
        log_access(person, via=PersonAccess.VIA_ENVELOPE, workspace_slug=workspace_slug,
                   reader_user=reader_user, reader_agent=agent, turn=turn, had_context=bool(facts))
    grant = read_grant or write_grant
    can_read = read_grant is not None
    can_write = write_grant is not None
    return {
        "id": person.pk,
        "display_name": display_name(person),
        "email": email_of(person),
        # The workspace these facts are from, and where writes land.
        "workspace": workspace_slug,
        # The person's agent memory as it applies in this turn's session
        # (`hcp.effective`): record = agents may learn about them; use = agents may
        # be told it; `available` = what the person allows at all.
        "hcp": switches,
        "facts": [fact_dict(f) for f in facts],
        # HCP: the grant this turn acts under (None = nothing granted to this agent
        # for what is on), how to recall more (only with use granted), and how to
        # record (only with record granted).
        "grant": ({"id": f"urn:uuid:{grant.grant_id}", "client": grant.client_name,
                   "scopes": list(grant.scopes or []),
                   "restrictions": list(grant.restrictions or []),
                   "reach": hcp.reach_label(hcp.grant_sources(grant))}
                  if grant is not None else None),
        # v2 6.4: what the person said agents may do with what they were told; the envelope is
        # a disclosure, so it carries them (never the agent's to ignore, never a permission).
        "directives": hcp.rules.delivered(read_grant, facts) if read_grant is not None else [],
        "recall": ({"tool": "hcp_searchPreferences", "turn": str(turn.pk),
                    "categories": hcp.rules.permitted(read_grant, hcp.categories_for(read_grant, "read")),
                    "hint": "Only the entries relevant to the message are above. To recall "
                            "more about this person, call hcp_searchPreferences with a query, "
                            "the categories, a purpose and turn=<this turn id>."}
                   if can_read else None),
        "record": ({"tool": "hcp_addPreference", "turn": str(turn.pk),
                    "categories": hcp.rules.permitted(write_grant, hcp.categories_for(write_grant, "write"))}
                   if can_write else None),
        # v1.1, additive: the projects (of this workspace's agents) they take
        # part in, most recently active first, at most 5. Not archived ones.
        "projects": envelope_projects(person, workspace_slug),
        "see_all": SEE_ALL,
    }


def envelope_projects(person: Person, workspace_slug: str | None) -> list[dict]:
    from apps.agents import participants

    if not workspace_slug:
        return []
    rows = participants.projects_of(person, workspace_slug, reader=None, limit=participants.ENVELOPE_PROJECTS,
                                    include_archived=False)
    return [{"id": r.project_id, "ext_id": r.project.ext_id, "name": r.project.name,
             "agent": (r.project.agent_slug or "")} for r in rows]


# --- Contact.notes, mirrored into a fact (v1.1) -----------------------------------
#
# `Contact.notes` is free text a human or agent wrote about a correspondent. The
# brain is the one place agents read what canopy knows about a person, so the
# notes are MIRRORED into a single `role` fact (declared, asserted by nobody),
# tagged with `source_contact` — the marker that makes this idempotent. The
# notes field stays; it is not a second place to look.

#: The `kind` a mirrored note is filed as. Notes are overwhelmingly "who this
#: person is"; classifying free text would be a model call canopy does not make.
NOTES_KIND = PersonFact.ROLE


def notes_statement(notes: str) -> str:
    """The first 500 characters of the notes, flattened to one line."""
    return " ".join((notes or "").split())[:PersonFact.STATEMENT_MAX]


def mirror_contact_notes(contact: Contact, *, by=None) -> PersonFact | None:
    """Make the contact's live mirrored fact say what its notes say.

    * notes empty → the live mirror (if any) is retracted; returns None.
    * same text as the live mirror → nothing changes; returns it.
    * otherwise → a new fact, superseding the previous mirror.
    """
    from . import services

    statement = notes_statement(contact.notes)
    current = (PersonFact.objects.filter(source_contact=contact, superseded_at__isnull=True,
                                         retracted_at__isnull=True)
               .order_by("-created_at", "-pk").first())
    if not statement:
        if current is not None:
            retract(current, by=by)
        return None
    if current is not None and current.statement == statement:
        return current
    person = services.person_for(contact=contact)
    if person is None:
        return None
    if current is not None and (current.person_id != person.pk
                                or current.workspace_id != contact.workspace_id):
        retract(current, by=by)
        current = None
    # ATTESTED, not declared: someone other than the person wrote these notes
    # about them (HCP issuer-attested, 2.2.2).
    from . import hcp

    try:
        return record_fact(person=person, workspace=contact.workspace, kind=NOTES_KIND,
                           statement=statement, basis=PersonFact.ATTESTED,
                           supersedes=current, source_contact=contact,
                           provenance_source=f"integration:contact-notes:{contact.pk}")
    except hcp.SensitiveRefused:
        # Notes edited from inside a zero-data-retention session are not mirrored.
        logger.info("people: notes of contact %s not mirrored (zero data retention)", contact.pk)
        return current


def mirror_all_contact_notes() -> dict:
    """Mirror every contact's notes. Idempotent; returns counts."""
    seen = mirrored = 0
    for contact in Contact.objects.exclude(notes="").select_related("workspace").iterator():
        seen += 1
        if mirror_contact_notes(contact) is not None:
            mirrored += 1
    return {"contacts_with_notes": seen, "mirrored": mirrored}


def conversations(person: Person, agent, *, since: dt.datetime | None = None, limit: int = 200):
    """The turns `person` started WITH `agent` — directly or in one of its chats.

    The one new read of turn content the brain adds, and deliberately narrow:
    only that agent's turns, only ones this person initiated. Gating who may
    call it (the agent's own login, or its admins) is the route's job.
    """
    from apps.harness.models import Turn

    from . import hcp

    qs = (Turn.objects.filter(Q(agent=agent) | Q(chat_session__agent=agent))
          .filter(_initiated_by(person))
          # Its log is its readers' (`turn_access`), and this read goes to the agent's admins.
          .exclude(raised_from_task__project__visibility="personal"))
    if since is not None:
        qs = qs.filter(created_at__gte=since)
    # A zero-data-retention session's words never become facts, so they are never
    # handed to whatever derives facts from conversations (hcp.is_sensitive_turn).
    rows = qs.select_related("chat_session").order_by("-created_at")[:limit]
    return [t for t in rows if not hcp.is_sensitive_turn(t)]


def conversation_dict(turn) -> dict:
    return {
        "id": str(turn.pk),
        "created_at": turn.created_at.isoformat() if turn.created_at else None,
        "origin": turn.origin,
        "via": turn.initiator_via,
        "status": turn.status,
        "prompt": (turn.prompt or "")[:PROMPT_MAX],
        "result_note": turn.result_note or "",
        "chat_session_id": str(turn.chat_session_id) if turn.chat_session_id else None,
        "content_purged": turn.content_purged_at is not None,
    }
