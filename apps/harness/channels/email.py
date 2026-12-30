"""Email as a way in to a turn: who wrote in, whether they are refused at the
way in, and which conversation (session) the mail belongs to.

`services.enqueue_turn` asks `arrive` for every email turn with an agent, before
any generic work, and `log_unproven_member` once the turn exists. An inbound
email is an unauthenticated, spoofable identity: the recorded contact grants
nothing and only feeds later turns and routing. The one grant made here is
session participation for the MEMBERS on a thread, and only on this message's
proof (`admit_thread_people`; docs/architecture/access-sessions-and-people.md § Who is in a session,
docs/architecture/mail.md).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from email.utils import getaddresses

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.agents import refusals
from apps.agents.models import Agent, SenderTrust
from apps.canopy_sessions.models import SessionParticipant
from apps.canopy_sessions.participants import ensure_participant
from apps.contacts import services as contacts
from apps.contacts.models import Contact
from apps.workspaces import services as wsvc

from .. import initiator as who
from .. import sensitivity, session_sync, triggers
from ..ledger import append_events
from ..models import Turn

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmailArrival:
    """What an email turn is, once its sender and thread are known: the target
    (`agent`, or `session` with agent None once bound to the thread), the
    `initiator`, the agent's `trigger` this mail fires (or None), and — for a
    blocked sender — the `(turn, created)` already written CANCELLED, which is the
    whole answer."""

    agent: object
    session: object
    initiator: object
    refusal: tuple | None = None
    trigger: object = None


def arrive(agent, origin_ref, *, initiator=None, session=None, authserv_id=None,
           origin: str, idempotency_key: str, prompt: str, routing: str) -> EmailArrival:
    """Resolve an email turn's asker and conversation before it is enqueued."""
    # Record WHO wrote in, before the turn is bound to a session and the
    # agent reference is handed over below. Best-effort and deliberately
    # non-fatal: a contact is a convenience for later turns and for routing,
    # and mail must still be answered when it cannot be recorded.
    #
    # This GRANTS NOTHING — see apps.contacts.models. It is the one thing to
    # keep true here, because an inbound email is an unauthenticated,
    # spoofable identity and "a message creates a member" is exactly the
    # pattern this codebase spent a release removing from five endpoints.
    try:
        email_contact = record_email_contact(agent, origin_ref, authserv_id=authserv_id)
    except Exception:  # noqa: BLE001
        email_contact = None
        logger.exception("could not record the sender of an email turn")
    if email_contact is not None and email_contact.is_blocked:
        # Refused on the way in, and SAID so: the turn is written already
        # CANCELLED rather than not written. Three reasons. It keeps the
        # idempotency key, so the runner's next poll of the same unread
        # thread is a no-op instead of a fresh refusal. It needs no protocol
        # change — a runner older than this sees an ordinary 201, where a
        # 4xx would abort its whole mailbox poll and stall everyone else's
        # mail behind one blocked sender. And the refusal is visible in the
        # turn log, where "why did the agent never answer X" gets asked.
        # No session: a blocked person's thread is not a conversation.
        return EmailArrival(agent, session, initiator, refusal=refused_email_turn(
            agent, email_contact, origin=origin,
            idempotency_key=idempotency_key, prompt=prompt,
            origin_ref=origin_ref, routing=routing,
        ))
    trigger = None
    if initiator is None:
        # The one channel whose asker canopy can know on its own. NOT
        # `enqueued_by`: on an email turn that is the runner's account, and
        # recording it as the initiator is exactly the confusion this field
        # exists to end. No recordable sender -> unknown, honestly.
        subject = str((origin_ref or {}).get("subject") or "")
        member = member_behind_email(agent, email_contact)
        if member is None:
            trigger = trigger_behind_email(agent, email_contact, subject)
        if trigger is not None:
            # Not a person: the agent's own trigger, fired with the authority of
            # whoever set it up. The sender's contact rides along.
            initiator = triggers.initiator(trigger, contact=email_contact)
        elif member is not None:
            # A MEMBER of the agent's workspace, proven by THIS message's DMARC
            # alignment. The contact rides along so its profile still reaches
            # the agent; the person is who the turn acts for.
            initiator = who.Initiator(who.USER, "email", email_contact.last_auth_result,
                                      user=member, contact=email_contact)
        else:
            initiator = (who.for_contact(email_contact, via="email") if email_contact
                         else who.unknown(via="email"))

    if session is None:
        thread_id = str((origin_ref or {}).get("thread_id") or "")
        if thread_id:
            try:
                bound = session_sync.email_thread_session(
                    agent, thread_id, str((origin_ref or {}).get("subject") or ""))
                # A private (sensitive) conversation takes nothing from outside its
                # people (docs/architecture/tenancy-sensitive-conversations.md § Sensitive conversations):
                # the mail runs as the agent's own turn, beside it, not in it.
                if not sensitivity.is_sensitive(bound):
                    session = bound
                    agent = None      # the session now carries the agent
                    # Everyone on the thread who is a member is in the conversation
                    # (`admit_thread_people`). Never fatal: mail is answered either way.
                    try:
                        admit_thread_people(session, origin_ref, email_contact)
                    except Exception:  # noqa: BLE001
                        logger.exception("could not admit the people on an email thread")
            except Exception:  # noqa: BLE001
                # Degrade to the previous behaviour. A turn that runs without a
                # session is the status quo; a turn that fails to EXIST because
                # its session could not be made is a regression, and mail is not
                # a surface that tolerates one.
                logger.exception("could not bind an email turn to a session")
                session = None
    return EmailArrival(agent, session, initiator, trigger=trigger)


def admit_thread_people(session, origin_ref, contact) -> list:
    """Make the canopy members on this message's thread participants of its session.

    A session is visible to the people who were in the conversation where it
    happened (docs/architecture/access-sessions-and-people.md § Who is in a session). For mail that is
    everyone on the thread: the From, To and Cc of each inbound message, admitted as
    each message arrives, so someone copied in later joins then.

    Only on THIS message's proof. Its From must be aligned (DMARC, or DKIM signed by
    the From: domain) on our own receiver's verdict — the bar `member_behind_email`
    links a sender with. An unaligned message admits nobody, not even its To/Cc: a
    forged From could otherwise Cc a member into a thread they were never on and
    hand them its history. An aligned message's To/Cc are who its real, proven
    sender addressed it to — the people email itself shows the thread to — so they
    are admitted whether that sender is a member or an outside correspondent.

    Each address must resolve to exactly one canopy user who provably holds it
    (`address_holder`) AND is a member of the session's workspace. A non-member, a
    contact, an agent's own login is never added. Never into a
    sensitive conversation (`admit_addresses`). Returns the users added or already in.
    """
    if session is None or contact is None or not contact.email:
        return []
    if contact.last_auth_result not in Contact.EMAIL_ALIGNED:
        return []
    ref = origin_ref if isinstance(origin_ref, dict) else {}
    return admit_addresses(session, [contact.email, *address_list(ref.get("to")),
                                     *address_list(ref.get("cc"))])


def admit_mail_people_to_work(session, turn) -> list:
    """The members a verified message was addressed to may READ the work session it
    ran in. The anchor holds nothing to read; this is where the thread's answer is.

    Only this message's people, not the anchor's: a thread can hold both an admin's
    full session and a confined caller's (`#<Turn.capability>`), and a caller's Cc must not
    open the admin's. VIEWER, because a work session is a live agent: typing into it
    stays with the agent's admins, who have that through `access.role_for` anyway. A
    row someone already has keeps its role. Only a person's or a contact's mail with
    this message's alignment on the turn, and never a turn linked to another session."""
    if turn is None or session is None or turn.origin != Turn.ORIGIN_EMAIL:
        return []
    if (turn.initiator_kind not in (who.USER, who.CONTACT)
            or turn.initiator_assurance not in Contact.EMAIL_ALIGNED):
        return []
    if not Turn.objects.filter(pk=turn.pk, canopy_session=session).exists():
        return []
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    addresses = [*address_list(ref.get("from")), *address_list(ref.get("to")),
                 *address_list(ref.get("cc"))]
    return admit_addresses(session, addresses, role=SessionParticipant.VIEWER)


def admit_addresses(session, addresses, *, role: str = SessionParticipant.EDITOR) -> list:
    """The members behind `addresses` become participants of `session` (EDITOR unless
    `role` says otherwise).

    The caller has already decided these addresses are trustworthy as the thread's
    people (`admit_thread_people`: an aligned inbound message; `apps/mail` sending:
    the agent's own reply). This only resolves and admits, by the same rule for
    every address: one provable holder, a member of the session's workspace, a
    person (not an agent login). Never into a sensitive
    conversation — `ensure_participant` refuses one anyway; this says so first.
    """
    if session is None or sensitivity.is_sensitive(session):
        return []
    admitted, seen = [], set()
    for raw in addresses or ():
        addr = contacts._normalize(str(raw or ""))
        if not addr or addr in seen:
            continue
        seen.add(addr)
        user, membership = address_holder(addr, session.workspace_id)
        if user is None or membership is None or not _is_person(user):
            continue
        if ensure_participant(session, user, role) is not None:
            admitted.append(user)
    return admitted


MAX_THREAD_ADDRESSES = 50

#: On `origin_ref`, True when its parsed `to` and `cc` lists hold everyone the headers named.
RECIPIENTS_READ = "recipients_read"


def address_list(value) -> list[str]:
    """`origin_ref["to"]`/`["cc"]` as a list of addresses: a list, or one header
    string ("A <a@x>, b@y"). Capped, like a send's recipients."""
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = [str(v) for v in value if v]
    else:
        return []
    return [a for _, a in getaddresses(values) if a][:MAX_THREAD_ADDRESSES]


_ADDRESS_LIKE = re.compile(r"""[^\s<>(),;:"\[\]]+@[^\s<>(),;:"@\[\]]+""")


def addresses_in_full(value) -> set[str] | None:
    """Every address a To or Cc names, lowercased, or None when any part of it cannot be read as one: what a caller asks
    when an address it missed would matter (`address_list` drops what it cannot parse, and stops at its cap). Text that
    looks like an address in a display name counts as one."""
    if value is None or value in ("", [], ()):
        return set()
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) and v.strip() for v in values):
        return None
    out: set[str] = set()
    named = 0
    for v in values:
        parsed = [a for _, a in getaddresses([v])]
        found = _ADDRESS_LIKE.findall(v)
        if not parsed or any("@" not in a for a in parsed) or ";" in v or len(found) != v.count("@"):
            return None
        named += len(parsed)
        out.update(a.strip("'").lower() for a in [*parsed, *found])
    return out if named <= MAX_THREAD_ADDRESSES else None


def _is_person(user) -> bool:
    """A human account, not an agent's own login. Participation is for people; an
    agent reaches another agent's work through a thread or a dispatch, never as an
    editor of its conversations."""
    return not Agent.objects.filter(user=user).exists()


def record_email_contact(agent, origin_ref, *, authserv_id: str | None = None):
    """Upsert a Contact for an email turn's sender, in the AGENT's workspace.

    The agent's tenant, not the enqueuer's: `Turn.enqueued_by` on an email turn
    is the runner's own account (see `apps.harness.actors`), so keying the
    contact off the caller would file every correspondent under the runner
    owner. The sender is in `origin_ref["from"]`, written by the inbox watcher.

    The grade comes from `origin_ref["headers"]` — the newest message's
    `Authentication-Results` headers, shipped by the runner — read against
    `settings.INBOUND_EMAIL_AUTHSERV_ID`. WHICH receiver is trusted is canopy's
    decision, never the poster's: an `authserv_id` or a pre-digested
    `authentication_results` string in the payload is ignored, because either
    would let whoever posts the turn write the verdict on their own mail. A turn
    with no headers (a runner older than this) is graded `none`, honestly.
    """
    ref = origin_ref if isinstance(origin_ref, dict) else {}
    sender = str(ref.get("from") or "")
    if not sender:
        return None
    headers = ref.get("headers")
    # Returned so the turn can name its initiator (`apps/harness/initiator.py`):
    # the person who wrote in, not the runner that posted the turn.
    return contacts.record_inbound_sender(
        workspace=agent.workspace,
        address=sender,
        display_name=str(ref.get("from_name") or ""),
        headers=headers if isinstance(headers, list) else None,
        authserv_id=authserv_id or settings.INBOUND_EMAIL_AUTHSERV_ID,
    )


def address_holder(email: str, workspace_id: str):
    """`(user, role)` for the canopy user who provably holds `email`, and their
    role in `workspace_id` — `(None, None)` when no single user holds it, and
    `(user, None)` when one does but is not a member.

    The lookup `member_behind_email` links a sender with, shared with the caller
    envelope's `unproven_member` note so the two cannot drift. It says WHO an
    address belongs to and nothing about whether a given message proves it:
    answering that (this message's alignment) is each caller's own gate, and
    finding a user here grants nothing.
    """
    user = contacts.user_for_verified_email(email)
    if user is None:
        return None, None
    return user, wsvc.member_role(user, workspace_id)


def member_behind_email(agent, contact):
    """The canopy user who sent this email, when that can be PROVEN — else None.

    Why: an email sender is otherwise always a contact, so once an agent
    publishes a declared interface, its own staff writing in ("resume the run")
    would be confined as callers. The who-is-asking arrival rule (§2, D1) —
    existing accounts only, never created — applied to mail. All of:

      * THIS message is aligned (DMARC, or DKIM signed BY the From: domain) on our
        own receiver's verdict. SPF or unaligned DKIM
        alone do not tie the signature to the visible From; the best-ever grade
        says nothing about a spoof today.
      * exactly one canopy user provably holds that address
        (`contacts.services.user_for_verified_email`: a VERIFIED allauth email,
        or — with none — an agent's own login, `Agent.user`).
      * that user is a member of the agent's workspace, or a guest of it whom the
        agent's access list names (`named_guest`). A canopy account with no business
        in this tenant stays a contact.
      * the contact is not already linked to someone else.

    On success the contact is linked (`promote_to_user`), which grants nothing.

    The one exception to the alignment rule is a TEMPORARY `SenderTrust` an
    agent admin set for this exact address (`trusted_unaligned_sender`): a
    DKIM-signed but unaligned message from it passes the first check. Every other
    check still applies, and the contact is not linked.

    An automated sender is not a member: see `trigger_behind_email`.
    """
    if contact is None or not contact.email:
        return None
    trust = None
    if contact.last_auth_result not in Contact.EMAIL_ALIGNED:
        trust = trusted_unaligned_sender(agent, contact)
        if trust is None:
            return None
    user, role = address_holder(contact.email, agent.workspace_id)
    if user is None:
        return None
    if contact.user_id is not None and contact.user_id != user.pk:
        return None
    # A question about the SENDER's membership, asked through the one authorizer
    # (`address_holder` reads the role with `wsvc.member_role`).
    if role is None and not named_guest(agent, user):
        return None
    # Linking is for proven mail only: a temporary exception must not leave a
    # permanent link behind when it expires.
    if contact.user_id is None and trust is None:
        contacts.promote_to_user(contact, user)
    return user


def named_guest(agent, user) -> bool:
    """Is `user` an app member ("guest") of the agent's workspace (docs/architecture/access.md § App members)
    whom the agent's own access list names: by a person line, or by an `app_role` line naming an app role they
    hold now? Then THEIR proven mail is theirs, as a member's is, so the line can match them: an app member is
    outside every workspace line, and those two lines (each opening at most one entry for them) are the only
    ways they reach an agent. Every other check of `member_behind_email` still applies. An app member the list
    does not name stays a contact, as before."""
    from apps.agents import app_entries  # noqa: PLC0415 — as below
    from apps.agents.models import AgentGrant  # noqa: PLC0415 — models load with a call

    if not wsvc.is_member(user, agent.workspace_id, include_guests=True):
        return False
    if AgentGrant.objects.filter(agent=agent, kind=AgentGrant.PERSON, user=user).exists():
        return True
    return any(app_entries.holds_role(user, ln.subject_workspace_id, ln.app, ln.app_role)
               for ln in AgentGrant.objects.filter(agent=agent, kind=AgentGrant.APP_ROLE))


def trigger_behind_email(agent, contact, subject: str = ""):
    """The agent's `inbound_mail` trigger this message fires, when that can be
    PROVEN — else None. All of:

      * THIS message is aligned (DMARC, or DKIM signed BY the From: domain) on our
        own receiver's verdict — the same rule as a member's mail. A `SenderTrust`
        exception never applies: it names a member's address.
      * no canopy user provably holds the address (that is a member's mail, or a
        stranger account's; never a trigger's).
      * exactly one enabled trigger of THIS agent is bound to the address and its
        subject pattern matches (`triggers.for_inbound`). The binding is the
        agent's: an automated address is shared — `no-reply@sns.amazonaws.com`
        sends every AWS customer's alarms — so it is the agent's decision about
        some of its mail, not proof of who sent it.
      * its creator still holds the right to it (`triggers.refusal`). A stopped
        trigger does not fire; the mail stays the contact it is, and the
        `trigger_stopped` alert says why.

    The contact is NOT linked to anyone.
    """
    if contact is None or not contact.email:
        return None
    if contact.last_auth_result not in Contact.EMAIL_ALIGNED:
        return None
    user, _role = address_holder(contact.email, agent.workspace_id)
    if user is not None:
        return None
    trigger = triggers.for_inbound(agent, contact.email, subject)
    if trigger is None or triggers.refusal(trigger) is not None:
        return None
    return trigger


def trusted_unaligned_sender(agent, contact):
    """The `SenderTrust` that lets THIS unaligned message stand in for alignment,
    or None. Needs an unexpired rule for this agent and exact address AND a
    passing DKIM signature on the message (tier 2): the rule excuses whose key
    signed, never the absence of a signature. See `agents.models.SenderTrust`."""
    grade = contact.last_auth_result or Contact.AUTH_NONE
    if Contact.AUTH_RANK.get(grade, 0) < Contact.AUTH_RANK[Contact.TIER_SIGNED]:
        return None
    return SenderTrust.active_for(agent.pk, contact.email)


def log_unproven_member(turn) -> None:
    """Record the envelope's `unproven_member` (and `sender_trust`) on the turn's
    event ledger.

    Where an owner already reads a turn's history (`read_turn_events`, the
    activity drill-down): "a member wrote in, but this message could not be tied
    to their account, so they were treated as a contact".
    Logging only — it grants nothing, and the turn's initiator, profile and
    grant are already decided by the time this runs. Never raises: a log line
    is not worth failing to enqueue someone's mail.
    """
    from .. import caller_context  # cycle: caller_context imports address_holder from here

    try:
        note = caller_context.unproven_member(turn)
        if note is not None:
            append_events(turn, [{"kind": caller_context.UNPROVEN_MEMBER_EVENT, "payload": note}])
        trust = caller_context.sender_trust(turn)
        if trust is not None:
            append_events(turn, [{"kind": caller_context.SENDER_TRUST_EVENT, "payload": trust}])
    except Exception:  # noqa: BLE001
        logger.exception("could not log the sender's standing for turn %s", turn.pk)


def refused_email_turn(agent, contact, *, origin, idempotency_key, prompt,
                        origin_ref, routing) -> tuple[Turn, bool]:
    """Write an email turn from a BLOCKED contact as already cancelled."""
    scope = Turn.scope_for(agent=agent)
    existing = Turn.keyed(idempotency_key, scope).first()
    if existing is not None:
        return replay_email(existing, agent), False
    # Never why they were blocked: that is an admin's note about a person, kept on the contact.
    note = refusals.make(refusals.Code.SENDER_BLOCKED, agent=agent).result_note
    try:
        with transaction.atomic():
            turn = Turn.objects.create(
                **who.for_contact(contact, via="email").fields(),
                agent=agent,
                origin=origin,
                idempotency_key=idempotency_key,
                prompt=prompt,
                origin_ref=origin_ref or {},
                routing=routing,
                status=Turn.CANCELLED,
                finished_at=timezone.now(),
                result_note=note,
            )
    except IntegrityError:
        replay = Turn.keyed(idempotency_key, scope).first()
        if replay is not None:
            return replay_email(replay, agent), False
        raise
    logger.info("email turn %s refused: contact %s is blocked", turn.pk, contact.pk)
    from apps.agents import turn_context  # noqa: PLC0415 — it reads this package

    from .. import turn_snapshot  # noqa: PLC0415 — as above

    turn_snapshot.record(turn, turn_snapshot.ENQUEUE, context=turn_context.blocked_sender(turn, agent))
    # Refused whatever the rules say; the workspace's `blocked-sender` rule
    # decides what is recorded and who is told.
    from apps.admission import evaluate as admission

    admission.at_refusal(turn, sender="blocked")
    return turn, True


def replay_email(existing: Turn, agent) -> Turn:
    # The same mail may have become a session turn before its sender was
    # blocked, so the replay is honoured for any turn this agent acts in.
    acting = existing.acting_agent
    if acting is None or acting.pk != agent.pk:
        from ..services import IdempotencyConflict  # cycle: services calls arrive()

        raise IdempotencyConflict()
    return existing
