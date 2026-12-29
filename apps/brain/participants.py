"""Who is in a source, and why a source is sealed: both read from what canopy already knows.

Participants are filled ONLY from existing rows: the session's creator, its `SessionParticipant`
rows, everyone who wrote a line in it (`Message.author`) or started a turn in it
(`Turn.initiator_user` / `initiator_contact`), including people since taken out of it (as
`canopy_sessions.access.others_in_it` counts them), and the owner of the box a runner-discovered
session ran on.
Agents are never participants: an agent's own login is not a person who agreed to anything.
A contact is one, and makes a source ineligible for every shared use. A person who has an account and writes in by
email is not one: canopy keeps the address-book entry for their address on the turn beside them
(`channels.email.member_behind_email`), and `own_mail_only` says when that entry is only them."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

from allauth.account.models import EmailAddress
from django.db.models import F, Q
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Lower

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.contacts.models import Contact
from apps.harness import initiator as who
from apps.harness import runner_requirements as rr
from apps.harness import sensitivity
from apps.harness.channels.email import RECIPIENTS_READ, addresses_in_full
from apps.harness.models import PendingMail, Turn
from apps.workspaces import services as wsvc

from .models import BRAIN_RUN_KEY, BrainSource, SourceParticipant


def is_agent_login(user) -> bool:
    """Is `user` (a user or a user id) an agent's own canopy login: never a person, never a participant."""
    pk = getattr(user, "pk", user)
    return pk is not None and Agent.objects.filter(user_id=pk).exists()


def sealed_reason(session) -> str:
    """Why this session is shut to every learning use, or "". Read live, never cached, and the
    sensitive test is `access._not_sensitive_q`'s: ANY runner requirement at all is sensitive
    (a new flag fails closed). `tests/test_brain_sources.py` holds the two together. A brain run's own
    conversation is sealed too: it is learning's output, never its input."""
    if session is None:
        return BrainSource.SEALED_DELETED
    if rr.METADATA_KEY in (session.metadata or {}):
        return BrainSource.SEALED_SENSITIVE
    if session.contact_id is not None:
        return BrainSource.SEALED_CONTACT
    if session.content_deleted_at is not None:
        return BrainSource.SEALED_DELETED
    if BRAIN_RUN_KEY in (session.metadata or {}):
        # A learning run's conversation retells the sessions it read; its only "participant" is the admin its
        # turn answers to. Learning from it would launder what those sessions allowed into another class.
        return BrainSource.SEALED_BRAIN_RUN
    return ""


#: What `own_mail_only` reads of a turn's `origin_ref`, each on its own: the rest of it (headers) is large.
_OF_THE_MAIL = ("to", "cc", "message_count", "thread_id", "backend", "coalesced_messages", "coalesced_keys", RECIPIENTS_READ)


def _mail_turns(where: Q) -> list[dict]:
    """The email turns `where` finds, and any other with a contact on it, oldest first."""
    return list(Turn.objects.filter(where).filter(Q(origin=Turn.ORIGIN_EMAIL) | Q(initiator_contact__isnull=False))
                .order_by("created_at", "pk")
                .values("pk", "origin", "chat_session_id", "canopy_session_id", "initiator_kind", "initiator_user_id",
                        "initiator_contact_id", "initiator_assurance", their=F("initiator_contact__user_id"),
                        **{f"m_{k}": KeyTransform(k, "origin_ref") for k in _OF_THE_MAIL}))


def _their_own(t: dict) -> bool:
    """Is this turn an email its person provably sent, the contact on it being the entry for that same person? One that
    took in more mail while it waited (`mail_coalesce`) names only the newest message's people, so it is not. Nor is
    one from a canopy mailbox that does not say its lists hold everyone the headers named, or one on no thread's
    conversation."""
    return (t["origin"] == Turn.ORIGIN_EMAIL and t["initiator_kind"] == who.USER and t["initiator_user_id"] is not None
            and t["initiator_assurance"] in Contact.EMAIL_ALIGNED
            and t["initiator_contact_id"] is not None and t["their"] == t["initiator_user_id"]
            and t["chat_session_id"] is not None and isinstance(t["m_thread_id"], str) and bool(t["m_thread_id"])
            and not (t["m_coalesced_messages"] or t["m_coalesced_keys"])
            and (t["m_backend"] != "ses" or t[f"m_{RECIPIENTS_READ}"] is True))


def _written_to(t: dict) -> set[str] | None:
    """Everyone the message was addressed to, or None when it does not say, or not clearly."""
    to, cc = addresses_in_full(t["m_to"]), addresses_in_full(t["m_cc"])
    return to | cc if to and cc is not None else None


def _whole_thread(turns: list[dict]) -> bool:
    """Do `turns`, one mail thread's in order, account for every message on it: from its first message, with no more
    between two of them than one reply? A message that started no turn may be anyone's."""
    before = -1
    for t in turns:
        count = t["m_message_count"]
        if not isinstance(count, int) or isinstance(count, bool) or not before < count <= before + 2:
            return False
        before = count
    return len({t["m_thread_id"] for t in turns}) == 1


#: `{thread id: messages on it now}` for threads of canopy's own mailboxes. The app that keeps them fills it in at
#: startup; until one does, none is known, so none is accounted for.
_hosted_counts: Callable[[set[str]], dict[str, int]] = lambda thread_ids: {}


def register_hosted_counts(counts: Callable[[set[str]], dict[str, int]]) -> None:
    global _hosted_counts
    _hosted_counts = counts


def _with_more_mail(on_thread: dict) -> set:
    """Those of the threads (`{conversation: its mail turns}`) with mail on them that its turns do not show: a turn of
    the same agent for the same thread kept out of its conversation (a blocked sender's, one that could not be bound),
    mail held for later, or, in a canopy mailbox, more messages than its last turn saw and one reply."""
    if not on_thread:
        return set()
    thread = {sid: turns[-1]["m_thread_id"] for sid, turns in on_thread.items()}
    agent = dict(Session.objects.filter(pk__in=on_thread).values_list("pk", "agent_id"))
    apart = set(Turn.objects.filter(origin=Turn.ORIGIN_EMAIL, chat_session__isnull=True, agent_id__in=set(agent.values()) - {None},
                                    origin_ref__thread_id__in=set(thread.values()))
                .annotate(of=KeyTransform("thread_id", "origin_ref")).values_list("agent_id", "of"))
    out = {sid for sid in on_thread if agent.get(sid) is None or (agent[sid], thread[sid]) in apart}
    out.update(PendingMail.objects.filter(session__in=on_thread).values_list("session_id", flat=True))
    hosted = {sid: turns[-1] for sid, turns in on_thread.items() if turns[-1]["m_backend"] == "ses"}
    now = _hosted_counts({t["m_thread_id"] for t in hosted.values()}) if hosted else {}
    return out | {sid for sid, t in hosted.items() if now.get(t["m_thread_id"]) not in (t["m_message_count"], t["m_message_count"] + 1)}


def own_mail_only(session_ids) -> set:
    """Those of `session_ids` where every contact on a turn is only the address-book entry of the person the turn is
    for: each is an email that person provably sent (`_their_own`), and every message on its mail thread, wherever its
    work ran, is one of these and went only to people in the session (by a verified address) and to agents of its
    organisation. Read live, for many sessions at once, by both `people_of` and `eligibility`'s listing. Anything
    missing or unclear is a no: someone else's words may be in the thread."""
    ids = set(session_ids)
    if not ids:
        return set()
    of: dict = defaultdict(list)
    on_thread: dict = defaultdict(list)
    for t in _mail_turns(Q(chat_session_id__in=ids) | Q(canopy_session_id__in=ids)):
        for sid in {t["chat_session_id"], t["canopy_session_id"]} & ids:
            of[sid].append(t)
        if t["chat_session_id"] in ids:
            on_thread[t["chat_session_id"]].append(t)
    of = {sid: own for sid, own in of.items() if all(map(_their_own, own))}
    # A mail turn's `chat_session` is its thread's conversation; its work may run in another.
    elsewhere = {t["chat_session_id"] for own in of.values() for t in own} - ids
    for t in _mail_turns(Q(chat_session_id__in=elsewhere)) if elsewhere else ():
        on_thread[t["chat_session_id"]].append(t)
    anchors = {sid: {t["chat_session_id"] for t in own} for sid, own in of.items()}
    whole = {a: on_thread[a] for a in set().union(*anchors.values())
             if all(map(_their_own, on_thread[a])) and _whole_thread(on_thread[a])}
    more = _with_more_mail(whole)
    whole = {a: turns for a, turns in whole.items() if a not in more}

    addressed: dict = {}
    senders: dict = {}
    for sid, threads in anchors.items():
        if not threads <= whole.keys():
            continue
        mail = [t for a in threads for t in whole[a]]
        written = [_written_to(t) for t in mail]
        if None not in written:
            addressed[sid] = set().union(*written)
            senders[sid] = {t["initiator_user_id"] for t in mail}
    if not addressed:
        return set()

    people: dict = defaultdict(set)
    here: dict = {}
    for sid, workspace, creator in (Session.objects.filter(pk__in=addressed)
                                    .values_list("pk", "workspace_id", "created_by_id")):
        here[sid] = workspace
        people[sid] = {creator, *(t["initiator_user_id"] for t in of[sid])} - {None}
    for sid, uid in SessionParticipant.objects.filter(session_id__in=addressed).values_list("session_id", "user_id"):
        people[sid].add(uid)
    asked = set().union(*addressed.values())
    holders: dict = defaultdict(set)
    for email, uid in (EmailAddress.objects.annotate(low=Lower("email")).filter(low__in=asked, verified=True)
                       .values_list("low", "user_id")):
        holders[email].add(uid)
    agents: dict = defaultdict(set)
    for email, workspace in (Agent.objects.annotate(low=Lower("email")).filter(low__in=asked)
                             .values_list("low", "workspace_id")):
        agents[email].add(workspace)
    root = wsvc.tree_roots({*here.values(), *(ws for each in agents.values() for ws in each)} - {None})

    def one_of_us(sid, address) -> bool:
        if address in agents:                # one that another organisation's agent claims too is not surely ours
            return {root.get(ws) for ws in agents[address]} == {root.get(here[sid])}
        return bool(holders[address]) and holders[address] <= people[sid]

    return {sid for sid, to in addressed.items()
            if here.get(sid) and senders[sid] <= people[sid] and all(one_of_us(sid, a) for a in to)}


def people_of(session) -> list[tuple[str, int | None, int | None]]:
    """`(how, user_id, contact_id)` for each person whose words are in `session`, once each."""
    found: dict[tuple, str] = {}
    if session.created_by_id is not None:
        found[("u", session.created_by_id)] = SourceParticipant.CREATOR
    for uid in SessionParticipant.objects.filter(session=session).values_list("user_id", flat=True):
        found.setdefault(("u", uid), SourceParticipant.PARTICIPANT)
    for kind, pk in spoke_in(session):           # their words stay in it after they are taken out
        found.setdefault((kind, pk), SourceParticipant.PARTICIPANT)
    if session.contact_id is not None:
        found[("c", session.contact_id)] = SourceParticipant.PARTICIPANT
    if session.created_by_id is None and session.agent_id is None:
        binding = getattr(session, "runner_binding", None)
        runner = getattr(binding, "runner", None)
        if runner is not None and runner.owner_id is not None:
            found.setdefault(("u", runner.owner_id), SourceParticipant.BOX_OWNER)
    agent_logins = set(Agent.objects.filter(user_id__in=[k[1] for k in found if k[0] == "u"])
                       .values_list("user_id", flat=True))
    return [(how, key[1] if key[0] == "u" else None, key[1] if key[0] == "c" else None)
            for key, how in found.items() if not (key[0] == "u" and key[1] in agent_logins)]


def spoke_in(session) -> set[tuple[str, int]]:
    """`("u", user_id)` / `("c", contact_id)` for everyone who wrote a line in `session` or started a
    turn in it, whether or not they are still in it. Someone who wrote in by email is once, as the user, when their
    address-book entry is only them (`own_mail_only`)."""
    out: set[tuple[str, int]] = set()
    turn_contacts: set[int] = set()
    for author in (session.messages.filter(author__isnull=False).values_list("author", flat=True).distinct()):
        if not isinstance(author, dict):
            continue
        for key, kind in (("user_id", "u"), ("contact_id", "c")):
            try:
                pk = int(author.get(key)) if author.get(key) is not None else None
            except (TypeError, ValueError):
                pk = None
            if pk is not None:
                out.add((kind, pk))
    for uid, cid in (Turn.objects.filter(sensitivity.turns_of_q(session.pk))
                     .filter(Q(initiator_user__isnull=False) | Q(initiator_contact__isnull=False))
                     .values_list("initiator_user_id", "initiator_contact_id").distinct()):
        if uid is not None:
            out.add(("u", uid))
        if cid is not None:
            turn_contacts.add(cid)
    if turn_contacts and not own_mail_only([session.pk]):
        out.update(("c", cid) for cid in turn_contacts)
    return out
