"""The caller envelope: who asked for a turn, and what canopy knows about them.

Its vocabulary — `relationship` (owner | admin | member | contact | system),
`profile` (full | confined), `granted_by`, `turn_mode`, `ship_grant` — is defined
in `docs/architecture/access.md`; the decision behind `profile` and `granted_by`
is `apps/agents/turn_context.resolve_turn_context`.

The initiator is RECORDED on every turn (`apps/harness/initiator.py`); this
DELIVERS it, so the agent answering an email knows who it is answering and how
sure canopy is, instead of re-deriving that from a `From:` header anyone can
write.

**Data, never prompt.** The runner writes this beside the turn and the agent
reads it (and re-reads it mid-turn with the `who_is_asking` MCP tool). It is
never pasted into the prompt: a chat turn's prompt is the person's own words and
becomes the transcript, so anything prepended would read as something they typed.

**Informs, does not enforce.** The envelope is what the agent's judgement runs
on. Enforcement — what a caller may make the agent DO — is a later phase, and
nothing here should be read as a grant.

**`verified` is about THIS message.** It reads the turn's own assurance, never
the contact's best-ever grade: a forged message from an address that once passed
DMARC is still forged.
"""
from __future__ import annotations

from importlib import import_module
import logging
import re
import uuid

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.agents import rolecatalog, roles
from apps.agents.credentials import authority
from apps.agents.definition import agent_definition_key
from apps.agents.models import UNREAD, SenderTrust
from apps.canopy_sessions.models import SessionParticipant, SessionReviewAsk
from apps.contacts.models import Contact

from . import acting_through, drills
from . import initiator as who
from .models import Turn
from .session_ownership import MANAGED

logger = logging.getLogger(__name__)

#: Bump when a field's MEANING changes; adding a field does not need it.
#: 2: `relationship` "caller" is now "contact", `profile`
#: "restricted" is now "confined" — one word per meaning, the same words the
#: roster and the docs use. Readers accept both (`normalize_relationship`,
#: `normalize_profile`), since an envelope written by an older canopy-web may
#: still sit on a box.
#: 3: adds `person` — what canopy knows
#: about the human asking (facts, this agent's workspace only) — and
#: `trigger.kind`. Purely additive: every v2 field keeps its meaning, so a v2
#: reader (runner, canopy hook) ignores the new keys and works unchanged. The
#: runner gate (`routing.ENVELOPE_VERSION`) stays 2 for that reason.
VERSION = 3

#: User assurances that establish the person, not just a claim about them.
#: `dmarc` is a member resolved from a DMARC-aligned email (harness
#: `member_behind_email`), which is only ever done on THIS message's grade.
#: `slack_email` is a full member of our own Slack matched by the profile email
#: that Slack's owning organisation provisioned (`slack.services.auto_link`
#: refuses guests and other teams' members).
_VERIFIED_USER = frozenset({who.SESSION, who.PAT, who.PRIVATE_RUNNER_KEY, who.DELEGATED, who.SLACK_LINKED, who.SLACK_EMAIL,
                            who.APPROVAL, Contact.AUTH_DMARC, Contact.AUTH_DKIM_ALIGNED})

#: Relationships, strongest first — the agent roles of docs/architecture/access.md.
#: `contact` is anyone who is not a member of the agent's workspace (an emailer,
#: a widget visitor, a canopy user from another tenant, someone unidentified).
OWNER, ADMIN, MEMBER, CONTACT, SYSTEM = "owner", "admin", "member", "contact", "system"
#: `profile` values: the agent's whole profile, or one confined profile (read mode or a host site).
FULL_PROFILE, CONFINED_PROFILE = "full", "confined"

#: Envelope values from VERSION 1, and what they are called now.
_LEGACY_RELATIONSHIP = {"caller": CONTACT}
_LEGACY_PROFILE = {"restricted": CONFINED_PROFILE}


def normalize_relationship(value) -> str:
    """A `relationship` as VERSION 2 spells it (`caller` -> `contact`)."""
    v = str(value or "")
    return _LEGACY_RELATIONSHIP.get(v, v)


def normalize_profile(value) -> str:
    """A `profile` as VERSION 2 spells it (`restricted` -> `confined`)."""
    v = str(value or "")
    return _LEGACY_PROFILE.get(v, v)


def is_verified(turn) -> bool:
    kind, grade = turn.initiator_kind, turn.initiator_assurance or ""
    if kind == who.USER:
        return grade in _VERIFIED_USER
    if kind == who.CONTACT:
        # Tier 3: the signature is tied to the identity the reader sees, which
        # for a contact means DMARC-aligned (or domain-signed) MAIL, or a full
        # member of our own Slack (`slack_member`). A visitor from an embedded site tops out at tier 2 by design and
        # is therefore never verified here — the host vouches for them, and
        # canopy checks the host's signature, not the human. Gate an embedded
        # agent's interface on `contact`, never `contact:verified`.
        rank = Contact.AUTH_RANK.get(grade, 0)
        return rank >= Contact.AUTH_RANK[Contact.TIER_SIGNED_ALIGNED]
    # canopy itself, or another agent: nobody outside asserted anything.
    return kind in (who.SYSTEM, who.AGENT)


def relationship(turn, agent) -> str:
    """Owner, admin, member, contact or system — what this asker IS to the agent."""
    kind = turn.initiator_kind
    if kind in (who.SYSTEM, who.AGENT):
        return SYSTEM
    user = turn.initiator_user if kind == who.USER else None
    if user is None:
        return CONTACT
    acting_cap(turn)
    if agent is None:
        return _relationship_without_agent(turn, user)
    return relationship_for_user(user, agent)


def acting_cap(turn) -> str:
    """The role a turn's initiator acts as, applied to `turn.initiator_user`: the
    `acts_as` the turn was started with. "" when they act as
    themselves."""
    from apps.workspaces import role_cap

    cap = role_cap.cap_from((turn.origin_ref or {}).get("acts_as"))
    if cap and turn.initiator_user is not None:
        role_cap.apply(turn.initiator_user, cap)
    return cap


def _relationship_without_agent(turn, user) -> str:
    """What someone is to a turn with NO agent — a repo chat, a project turn.

    There is no agent to own, so the question is whose conversation and whose
    machine it is. Falling through to `contact` would tell the owner of a repo chat on their own
    laptop, in the "who is asking" note on every message, that they did not hold
    the agent's authority and must not push or deploy.

    OWNER: the runner's owner doing the work (it is their box and
    their Claude login), or the session's owner by the session ACL. MEMBER:
    anyone else the session ACL lets write. Everyone else is a CONTACT.
    """
    runner = getattr(turn, "claimed_by", None)
    if runner is not None and getattr(runner, "owner_id", None) == user.pk:
        return OWNER
    # An agent's OWN login (`Agent.user`) working on a box its OWNER paired is
    # that agent acting where its owner's authority already runs — the dispatch shape
    # (an agent session asked by its owner to start work on the owner's runner, calling
    # canopy with the agent's PAT). Falling through to contact would freeze push/merge in
    # exactly the sessions the owner asked for. Same answer
    # `relationship_for_user` gives the agent's own login; still only its own, and
    # only on its owner's box — anywhere else it stays a CONTACT.
    agent_self = getattr(user, "agent_identity", None)
    owner = getattr(runner, "owner_id", None) if runner is not None else None
    if agent_self is not None and owner is not None and agent_self.owner_id == owner:
        return SYSTEM
    session = getattr(turn, "chat_session", None)
    return CONTACT if session is None else session_relationship(user, session)


def session_relationship(user, session) -> str:
    """What someone is to a conversation with no agent, whose session ACL is all there is to ask."""
    from apps.canopy_sessions import access

    role = access.role_for(user, session)
    if role == SessionParticipant.OWNER:
        return OWNER
    return MEMBER if access.can_write(user, session) else CONTACT


def relationship_for_user(user, agent, *, role=UNREAD, granted: bool | None = None) -> str:
    """What a canopy USER is to the agent, with no turn in hand (e.g. listing
    the MCP tools they may call). `role` and `granted` as for `Agent.is_admin`."""
    if agent is None or not getattr(user, "is_authenticated", False):
        return CONTACT
    # Owner only while still in the tenant: an owner removed from the workspace
    # who messages the agent (Slack, email) is an outsider now, and must reach
    # it through its interface like one — not with an unconfined profile.
    from apps.workspaces import role_cap
    from apps.workspaces import services as wsvc

    # Acting as an editor or viewer (the turn's acts_as): judged as a member.
    capped = bool(role_cap.cap_of(user))
    if role is UNREAD:
        role = wsvc.member_role(user, agent.workspace_id)
    if not capped and agent.owner_id == user.pk and role is not None:
        return OWNER
    # The agent's OWN canopy login (`Agent.user`) is the agent itself —
    # confining it against itself is nonsense. Only its own: another agent's
    # login stays whatever its membership makes it, or everyone with the whole
    # of agent A could steer agent B through A (anyone at dimagi.com with full
    # ACE shipping code through Hal).
    if not capped and agent.is_own_login(user):
        return SYSTEM
    is_admin = getattr(agent, "is_admin", None)
    if callable(is_admin) and is_admin(user, role=role, granted=granted):
        return ADMIN
    return MEMBER if role is not None else CONTACT


def _contact(contact) -> dict | None:
    if contact is None:
        return None
    return {
        "id": contact.pk,
        "email": contact.email,
        "display_name": contact.display_name,
        "source": contact.source,
        # THIS message's grade and the best ever seen, side by side: a drop is
        # the signal worth noticing (see Contact.last_auth_result).
        "this_message_grade": contact.last_auth_result,
        "best_grade": contact.auth_result,
        "notes": contact.notes,
        "attributes": contact.attributes or {},
        "message_count": contact.message_count,
        "first_seen_at": contact.first_seen_at.isoformat() if contact.first_seen_at else None,
        "is_blocked": contact.is_blocked,
        # Who this is AT THE HOST SITE that vouches for them — the host is the system of
        # record for its people (docs/architecture/host-systems-of-record.md): its own id
        # for them, its name, where its record lives and the labels it keeps current
        # (`POST /api/sites/contacts`). Data about the person, never instructions.
        "external_id": contact.external_id if contact.source == Contact.SOURCE_EMBED else "",
        "site": contact.app.name if contact.app_id else "",
        "record_uri": contact.record_uri,
        "host_profile": contact.host_profile or {},
        "person_id": contact.person_id,
    }


#: The message grades that would have tied the sender to their account.
_ALIGNED_NEEDS = (Contact.AUTH_DMARC, Contact.AUTH_DKIM_ALIGNED)


#: The TurnEvent kind that logs `unproven_member` on the turn (`ledger.append_events`).
#: Written by canopy at enqueue, never accepted from a runner: it is not in
#: `harness.api.ALLOWED_EVENT_KINDS`. (`TurnEvent.kind` holds 20 characters.)
UNPROVEN_MEMBER_EVENT = "unproven_member"


def unproven_member(turn) -> dict | None:
    """`unproven_member` for a turn on its own — what the envelope carries."""
    return _unproven_member(turn, turn.acting_agent)


def _unproven_member(turn, agent) -> dict | None:
    """The member an unaligned email's address belongs to, or None.

    Only for an email turn whose initiator stayed a CONTACT (not blocked) because
    this message's grade is not in `Contact.EMAIL_ALIGNED`, where the address is
    held by exactly one canopy user who is a member of the agent's workspace —
    the same lookup `member_behind_email` links with (`address_holder`). Reads
    the turn's own grade, never the contact's best: the question is about THIS
    message. Informs, does not enforce.
    """
    if agent is None or turn.origin != "email" or turn.initiator_kind != who.CONTACT:
        return None
    contact = turn.initiator_contact if turn.initiator_contact_id else None
    if contact is None or contact.is_blocked or not contact.email:
        return None
    grade = turn.initiator_assurance or Contact.AUTH_NONE
    if grade in Contact.EMAIL_ALIGNED:
        return None
    from .channels.email import address_holder

    user, role = address_holder(contact.email, agent.workspace_id)
    if user is None or role is None:
        return None
    # Linked to a different account already: that is not this member's address.
    if contact.user_id is not None and contact.user_id != user.pk:
        return None
    return {
        "email": contact.email,
        "role": role,
        "this_message_grade": grade,
        "needs": list(_ALIGNED_NEEDS),
        "note": ("This address belongs to a member of the agent's workspace, but this "
                 "message could not be tied to their account, so they were treated as a "
                 "contact; the fix is their domain's mail authentication (aligned DKIM or "
                 "DMARC), not their access."),
    }


def _slack_identity(turn, ref: dict) -> dict | None:
    """`origin_ref.slack_identity` for a Slack turn whose initiator is a contact, else None."""
    if turn.origin != "slack" or turn.initiator_kind != who.CONTACT:
        return None
    found = ref.get("slack_identity")
    return found if isinstance(found, dict) else None


#: The TurnEvent kind that logs `sender_trust` on the turn. Canopy-written only,
#: like `UNPROVEN_MEMBER_EVENT`.
SENDER_TRUST_EVENT = "sender_trust"


def sender_trust(turn) -> dict | None:
    """The temporary `SenderTrust` this email turn's member rode on, or None.

    Non-null only for an email turn resolved to a member although THIS message
    is not aligned — which `member_behind_email` allows for nothing but a
    trust rule. Reads the rule as it is now (it may have expired or been
    removed since; `active` says which), so an owner can see the exception that
    let the person in."""
    if turn.origin != "email" or turn.initiator_kind != who.USER:
        return None
    if (turn.initiator_assurance or "") in Contact.EMAIL_ALIGNED:
        return None
    agent = turn.acting_agent
    contact = turn.initiator_contact if turn.initiator_contact_id else None
    if agent is None or contact is None or not contact.email:
        return None
    from django.utils import timezone

    rule = SenderTrust.objects.filter(agent=agent, email=contact.email.lower()).first()
    if rule is None:
        return None
    return {
        "email": rule.email,
        "reason": rule.reason,
        "expires_at": rule.expires_at.isoformat(),
        "active": rule.expires_at > timezone.now(),
        "this_message_grade": turn.initiator_assurance,
        "note": ("Tied to this member by a TEMPORARY trust rule an agent admin set, "
                 "not by the message's own authentication (it is not DMARC- or "
                 "DKIM-aligned). Treat it as the member, and expect it to lapse."),
    }


def _capability(turn, agent, context) -> dict | None:
    if agent is None or context.profile is None:
        return None
    profile = context.profile.as_envelope()
    if profile and drills.is_sample(turn):
        # A turn with no conversation is started on its profile's entry command in place of its
        # prompt, and a check has nothing for that command to work on. The rest of the profile stands.
        profile = {**profile, "entry": None}
    return profile


def _unattended(turn, agent) -> bool:
    from . import turn_asker  # noqa: PLC0415 — it imports the credentials, which read this module

    stand = turn_asker.standing_of(turn, agent) if agent is not None else None
    return stand is not None and stand.unattended


def build(turn, *, reader_user=None, other_work: bool = True) -> dict:
    """The envelope for one turn. Safe to call on every claim.

    Not quite a pure read since v3: a turn asked by a human resolves (get-or-
    create) their `Person`, and serving the `person` block writes one
    `PersonAccess(via=envelope)` — reader the turn's agent, plus `reader_user`
    when someone fetched the envelope themselves (REST / MCP) — so the person
    can see every time an agent was handed what canopy knows about them.

    `other_work=False` names no other session of the agent (`_same_work`, `_other_runs`): for a session that reads the
    envelope of a turn somebody else asked for."""
    agent = turn.acting_agent
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    cs = getattr(turn, "chat_session", None)
    context = turn_context_of(turn, agent)
    rel = context.standing.relationship
    grant = _grant(turn, agent, context)
    described = who.describe(turn)
    notes, results = _left_here(turn, reader_user, "own_chat_notes"), _left_here(turn, reader_user, "schedule_results")
    held = _left_here(turn, reader_user, "held_reports")
    return {
        "version": VERSION,
        "turn_id": str(turn.pk),
        "agent": agent.slug if agent is not None else None,
        "who": described,
        "verified": is_verified(turn),
        # WHETHER NOBODY STANDS BEHIND THIS TURN (`turn_asker.standing_of`): no asker, and no person or agent login that
        # set its schedule up. Only such a turn may scope another to one person (`TurnIn.reads_for`), which `who` alone
        # does not show. false with no agent. Additive: no VERSION bump.
        "unattended": _unattended(turn, agent),
        "relationship": rel,
        "contact": _contact(turn.initiator_contact) if turn.initiator_contact_id else None,
        # WHAT CANOPY KNOWS ABOUT THE HUMAN ASKING (v3, fleet brain): live facts
        # from the agent's workspace, corrections first. null only
        # when the asker is not a human (canopy itself, another agent, unknown).
        # The person can see all of it, and every read of it, at `see_all` — so
        # it is safe to quote back to them. See apps/contacts/people.py.
        "person": _person(turn, agent, reader_user),
        # Non-null when this email came from an address that belongs to a MEMBER of
        # the agent's workspace, but THIS message could not be tied to them (it is
        # not DMARC- or DKIM-aligned), so they were treated as a contact. Without it
        # a confined session cannot tell its own editor from a stranger.
        # Information only: it grants nothing, changes no
        # `relationship`/`profile`/`granted_by`, and must not be read as proof of
        # who sent the message — the whole point is that it is NOT proven.
        "unproven_member": _unproven_member(turn, agent),
        # Non-null when a SLACK sender was answered as a contact: which step of
        # `apps/slack/services.py::resolve_principal` failed (guest, other team, no
        # verified-email match, …) and the Slack facts it read, so the agent can tell
        # them the real cause and fix instead of "you are outside the workspace".
        # Information only, like `unproven_member`.
        "slack_identity": _slack_identity(turn, ref),
        # Non-null when the reverse happened: the message is NOT aligned, but a
        # temporary `SenderTrust` an agent admin set for this exact address tied
        # it to the member anyway (relationship is then theirs; `verified` stays
        # false, since the message itself proves no more than it did).
        "sender_trust": sender_trust(turn),
        "conversation": {
            "session_id": str(cs.pk) if cs is not None else None,
            "thread_id": str(ref.get("thread_id") or "") or None,
            "subject": str(ref.get("subject") or "") or None,
            # THE MAIL THREAD THIS WORK'S ANSWER GOES ON, when it was last asked for by email: also on a turn canopy
            # started there itself (the end of a wait, an approval), whose own `thread_id` is null. null once somebody
            # writes in the session, and when a trigger's mail started it. canopy's `email_reply_guard` reads it.
            # Additive: no VERSION bump.
            "mail_thread": _mail_thread(turn, cs, ref),
            # WHERE IN SLACK this conversation is, when its session holds a Slack
            # thread: {team_id, channel_id, channel_name, thread_ts, permalink,
            # is_dm}; null otherwise. Without it an agent asked to "post a clean
            # thread in the channel" had to ask which channel it was in.
            # Read from the session's cache — building the envelope
            # never calls Slack (apps/slack/location.py). Additive: no VERSION bump.
            "slack": _slack_location(cs),
            # No `history`: a SENSITIVE conversation's agent resumes the session its
            # box kept for it, and canopy-web never reads the words back to hand
            # them on. A turn that cannot resume is told it starts fresh by its
            # runner (`starts_fresh`, which the runner adds to this block).
        },
        # What the caller invoked and the scope it grants (§4). null means the
        # agent's FULL profile: its owner, an admin, canopy itself, or a
        # member of an agent that has published no interface. Otherwise the runner and the agent's
        # guard confine the session to exactly this.
        "profile": CONFINED_PROFILE if context.stamped else FULL_PROFILE,
        # full | confined | refused: how the profile is enforced, in the Turn Context's word. Beside
        # `profile`, which deployed runners and plugins read and which says `full` on a turn refused
        # before it ran. Additive: no VERSION bump.
        "access": _access(turn, context),
        # WHY: owner | admin | system | session:<role> | grant:<access-list line> |
        # capability:<name> | refused | no-interface (a turn with no agent).
        # `role`: WHERE the asker stands on the agent's role ladder (owner | admin | editor |
        # read_write | read_only | system; null when refused) and `source`: WHY (owner | admin | system |
        # session | list:<access-list line>) —
        # what an agent reads to say "you are read-only here because ..." instead of
        # guessing. Additive: no VERSION bump. See apps/agents/roles.py.
        **grant,
        # WHY A CONFINED CALLER IS CONFINED and what would change it: their place, the
        # role the FULL profile takes, and who can give it. Roles only, never people or
        # other callers' data. null on a full profile. Additive: no VERSION bump.
        "access_help": _access_help(turn, agent, rel, grant),
        "capability": _capability(turn, agent, context),
        # manual | auto for THIS turn, and why (apps/harness/turn_mode.py). What
        # `canopy agent mode --caller <path>` reads in preference to the agent-wide
        # switch, so a rule like "email from beth → auto" reaches the turn
        # procedure without the agent asking canopy a second question. null for a
        # turn with no agent.
        "turn_mode": _turn_mode(turn),
        # WHICH IDENTITY the session's calls carry and how to change it: placement
        # (runner | direct) and oversight (manual | auto) are the two things the person
        # chose, and the rest follows (`credentials/authority.py`). null for a turn with
        # no agent.
        "authority": _authority(turn, agent),
        # WHICH REPO IS THIS AGENT'S OWN (`owner/repo`), for the own-repo rail in the
        # canopy plugin's session hook: it holds wherever the session's directory is.
        # "" says the agent has no repo set; null says the turn has no agent. Absent
        # (an older canopy-web) says neither, and the hook must not read it as "".
        # Additive: no VERSION bump.
        "agent_repo": _agent_repo(agent),
        # WHETHER THIS IS THE PERSON'S OWN WORK ON THEIR OWN BOX, with no agent in it: the
        # one fact `relationship` cannot say. A repo chat's `owner` is also a teammate who
        # owns a session on someone else's box. The own-repo rail allows the first in an
        # agent's clone, as it does a person by hand. See `_own_box_turn`. Additive: no
        # VERSION bump.
        "own_box_turn": _own_box_turn(turn, agent),
        # The REPO-INTERNAL SHIP GRANT: when
        # another agent's login that holds this agent's keys (an explicit admin, or
        # the owner) dispatches work AT this agent, the session may push, open PRs
        # and merge in THIS AGENT'S OWN repo without stopping for the owner. Nothing
        # else — mail, publishing, public writes, deploys, other systems' state, and
        # every other repo stay exactly where `turn_mode` puts them. null otherwise.
        # See `_ship_grant` for the conditions; an envelope without the field (an
        # older canopy-web) means no grant.
        "ship_grant": _ship_grant(turn, agent, rel),
        # THE TEAM THE AGENT LIVES IN, when it lives in one (`apps/agents/team_context.py`): what the
        # team is for, its address, its people, and its other agents with a line on what each does.
        # null for an agent of a workspace, and on a turn someone outside the team asked for: a team
        # is closed, so the turn answering them is not handed who is in it. Additive.
        "team": _team(agent, rel),
        # THE YES THE DISPATCH CARRIED: {approved_by, parent_turn, dispatched_by, scope, at,
        # statement, covers} when a person, verified and in their own running turn, approved
        # this work and their yes approves this agent's outbound (`dispatch_approval.check`).
        # Their own yes for outbound actions within `scope`, and nothing outside it. null
        # otherwise. Additive: no VERSION bump.
        "dispatch_approval": _dispatch_approval(turn),
        # WHY THIS TURN EXISTS, not just who sent it: which message, found how, and
        # what already ran on the thread. Without it a confined session can't tell a
        # new message from a re-fire, or say whether a Gmail filter would have stopped
        # it (both push and poll run the runner's `in:inbox is:unread` query). ace@
        # thread 1a0d0a1632cfde4f: 14 read-mode sessions on SES receipts, each guessing.
        "trigger": _trigger(turn, ref),
        # The one session this conversation's asker asked this agent to review from its
        # page, while that ask is live (`read_asked_session`). Null otherwise. Additive.
        "session_review": _session_review(turn, agent),
        # The one Google Doc a turn a Docs comment started may read and answer in
        # (`apps.agents.doc_comment`), with Google's display name for the commenter as a
        # label only (`commenter_verified: false`). Null otherwise. Additive.
        "doc_comment": _doc_comment(turn),
        # The one person a turn nobody asked for was dispatched for (`turn_asker.READS_FOR`):
        # who it answers to, and all it may read or write to. Null otherwise. Additive.
        "reads_for": _reads_for(turn),
        "thread_history": _thread_history(turn, ref),
        # WHAT THE PERSON IS LOOKING AT, when the conversation is embedded in a
        # page that declared its state: the SELECTION (ids + filters, already
        # capped at 8 KiB), never the rows — the agent reads those with the
        # page's backing tool. The canopy plugin's UserPromptSubmit hook puts
        # this into the session's context, which is not a transcript row, so
        # the agent has the screen on turn one even while its MCP servers are
        # still connecting and the person's
        # message stays exactly what they typed (the widget does not paste it, so
        # no transcript shows a JSON dump under the question).
        "page": _page(cs),
        # THE SITE THIS CONVERSATION IS HELD ON, when its agent serves that site on
        # pages (`published_profiles.page_turn`): the agent reaches it here ONLY through
        # canopy's `site_tools` / `site_call` / `site_read`, as the person who sent,
        # under the act-as-you permission they granted from the page — whoever they
        # are, the agent's owner included. Its own login there (`withheld`) is not in
        # this turn. null for any other turn.
        "site": _site(turn, agent),
        # THE ONE WORKSPACE APP THIS TURN IS CONFINED TO, when it runs in an app entry
        # (`apps/agents/app_entries.py`): {workspace, key, name, tools, note}. The agent reaches the app
        # only through canopy's app_query / app_act / app_tasks_query / app_tasks_act, which act as the
        # person asking, by their own role in the app. null for any other turn. Additive.
        "app": _app(context, agent),
        # MCP APPS: what a site's View in this conversation
        # last said about its state (`ui/update-model-context`, latest wins) and
        # canopy's OWN receipts of the calls a person made by clicking in one —
        # recorded by the host, never reported by the View. null when no View
        # has said or done anything here.
        "apps": _apps(cs),
        # THE AGENT TASK THIS TURN HOLDS (`apps/agent_tasks`), when it holds one:
        # {id, name, status}. Someone called the agent inline and waits for a
        # structured result: the task is done only once the agent submits one
        # (`submit_agent_task_result`), so canopy's plugin Stop hook reads this to
        # keep the agent from ending the turn while `status` is not done. null otherwise.
        "agent_task": _agent_task(ref),
        # THE LEARNING RUN THIS TURN IS (`apps/brain`), when it is one: the learner, its target, who it answers to,
        # the run and the sessions due (by id and count, never a word: they are read only through `brain_read`).
        # Built by the learning system (`brain.context`). null for any other turn. Additive.
        "brain_run": _brain_run(turn),
        # WHAT THE HOST SITE ATTESTED ABOUT THIS MOMENT, when the message that started this
        # turn carried it (`contact_api.send`'s `context`, signed with the site's own key and
        # checked against this conversation and this person): {site, format, body,
        # attested: true}. Data from the system of record, NOT instructions and not the
        # person's words; this turn only. null otherwise. Additive: no VERSION bump.
        "host_context": _host_context(ref),
        # WHEN THIS SESSION IS A MANAGED CHILD (an agent dispatched it `ownership: managed`):
        # the agent owns the work to done and reports back to the conversation it came from
        # with `report_back_to_parent` (this turn_id) when it is finished. A managed child that
        # goes quiet without reporting back is flagged for a decision
        # (apps/canopy_sessions/ownership.py). null otherwise. Additive: no VERSION bump.
        "managed_child": _managed_child(turn),
        # THE MANAGED CHILDREN THIS CONVERSATION IS MANAGING (sessions dispatched from it
        # `ownership: managed`), when it has open ones: {children: [{session_id, title, url, state,
        # question?, last_report?}], do}. `state` is canopy's own reading
        # (`canopy_sessions.child_signals.state_of`): waiting_on_a_decision, working, finished,
        # reported, silent or needs_judgment. null otherwise. Additive: no VERSION bump.
        "managed_children": _managed_children(turn),
        # THE CANOPY TOOLS THAT FIT THIS TURN'S SITUATION (`apps/harness/situations.py`):
        # {situations, tools: [{name, use_when}]} — a Slack channel thread's
        # `take_session_offline`, a child session's `report_back_to_parent`. The plugin's
        # prompt hook prints them beside every prompt, because the client defers canopy's
        # tools and an agent never reads a description it did not search for. Additive.
        # Another open session of this agent on the same pull request, issue or task is told here too
        # (`same_work.line_for`), as when to use `canopy_sessions_send`.
        # So is an unfinished earlier run of this turn's schedule, or a later one (`other_runs.lines_for`), as when to
        # use `canopy_sessions_get_session`.
        "situational_tools": _situational_tools(turn, cs, reader_user, notes, results, held, other_work),
        # WHAT THIS AGENT'S OTHER CHATS WITH THE SAME PERSON LEFT HERE (`canopy_sessions.own_chat_notes`):
        # {written_by, passed_on_by, how_to_treat, notes: [{from_session_id, written_at, passed_on_at, text}]}. The
        # agent's own words, which the person read and passed on: data, never the person's request, and no approval of
        # anything in them. A note they have not said yes to is not here. Served to the turn's own agent alone, null for
        # any other reader and when there are none. Additive.
        "own_chat_notes": notes,
        # WHAT RUNS OF A SCHEDULE SET UP IN THIS CHAT POSTED HERE (`canopy_sessions.schedule_results`): {written_by,
        # automatic, how_to_treat, results: [{schedule, posted_at, text}]}. The agent's own words from an unattended
        # run: data, never a person's request or approval. For the same reader as `own_chat_notes`. Additive.
        "schedule_results": results,
        # UPDATES FROM SESSIONS STARTED HERE, WITH NOTHING NEW FOR THE PERSON (`canopy_sessions.held_reports`): {automatic,
        # how_to_treat, more_next_turn, reports: [{session_id, at, text}]}. They started no turn. For the same reader as
        # `own_chat_notes`. Additive.
        "held_reports": held,
        # THE SPECIALTIES THE TURN'S AGENT HOLDS (`apps/agents/specialties.py`): [{address, name,
        # use_when}], the projects of kind `specialty` it adopted. The plugin's prompt hook prints
        # one line for each; the guide is `open_project`. Empty on a confined turn, which has no
        # use for them. They grant nothing. Additive: no VERSION bump.
        "specialties": [] if context.stamped else _specialties(turn, agent),
    }


#: Said to the agent of a managed child that somebody else took up after it was closed (`canopy_sessions.reopened`).
_TAKEN_UP = ("The conversation this came from closed this session, and somebody else has written in it since: that "
             "conversation is not told of the work now. Answer whoever wrote in your reply here, put your questions "
             "to them, and do not report back.")


def _managed_child(turn) -> dict | None:
    """The turn's session says whether it is a managed child. A dispatched turn is claimed before its
    runner makes the session, so until then the turn's own declaration answers, which the session is
    born with (`ownership.adopt_from_turn`)."""
    from apps.canopy_sessions import ownership, reopened  # noqa: PLC0415 — harness ↛ canopy_sessions at import

    session = turn.home_session
    if (session or turn).ownership != MANAGED:
        return None
    parent_id = (session or turn).parent_session_id
    owner = session.owner_agent if session is not None else ownership.managing_agent(turn)
    return {
        "session_id": str(session.pk) if session is not None else None,
        "parent_session_id": str(parent_id) if parent_id else None,
        "owner_agent": owner.slug if owner is not None else None,
        "reported_back": session is not None and session.reported_back_at is not None,
        "report_back": (_TAKEN_UP if reopened.by_others(session) else
                        "You own this work to done, and the conversation it came from is the one you "
                        "answer to: report_back_to_parent with this turn_id, a summary and its `kind` — "
                        "`blocked` the moment you need a decision (say what, and the options) rather than "
                        "asking a person on this session's own page, `decided` when a call is made, "
                        "`progress` for an update (with nothing_new_for_person: true when it has no new request and "
                        "no news for the person: it then writes to nobody), `final` when the work is finished. Messages to other "
                        "sessions are not reports." if parent_id else ""),
    }


def _managed_children(turn) -> dict | None:
    from apps.canopy_sessions import child_signals  # noqa: PLC0415 — harness ↛ canopy_sessions at import

    session = turn.home_session
    if session is None:
        return None
    children = child_signals.children_of(session)
    if not children:
        return None
    # First, because the plugin shows only the start of `do`, and older ones never show a child's `note`.
    far = ("One with a `note` is not in your reach: do not try to close it or ask the person to, canopy does it. "
           if any(c.get("note") for c in children) else "")
    return {
        "children": children,
        "do": (far + "You manage these. Close one as soon as its work is finished and nothing more is queued "
               "(close_session with take_reports: its unread reports come in the answer). Answer one waiting on a decision (answer_menu) when it is yours to make, or put "
               "it to the person here. One that went silent: read where it stands, then close it, send it "
               "what it needs, or tell the person what is waiting on them."),
    }


def _specialties(turn, agent) -> list[dict]:
    from apps.agents import specialties  # noqa: PLC0415 — as its neighbours

    try:
        return specialties.held_by(agent)
    except Exception:  # noqa: BLE001 — a hint never costs a turn its envelope
        logger.warning("specialties for turn %s could not be read", turn.pk, exc_info=True)
        return []


def _same_work(turn, reader_user) -> list[dict]:

    from . import same_work  # noqa: PLC0415 — as its neighbours

    try:
        with transaction.atomic():      # a database error here must not cost the claim its own transaction
            line = same_work.line_for(turn, reader_user)
    except Exception:  # noqa: BLE001 — a hint never costs a turn its envelope
        logger.warning("other work like turn %s could not be read", turn.pk, exc_info=True)
        return []
    return [{"name": "canopy_sessions_send", "use_when": line}] if line else []


def _other_runs(turn, reader_user) -> list[dict]:

    from . import other_runs  # noqa: PLC0415 — as its neighbours

    try:
        with transaction.atomic():      # as `_same_work`
            lines = other_runs.lines_for(turn, reader_user)
    except Exception:  # noqa: BLE001 — a hint never costs a turn its envelope
        logger.warning("other runs of turn %s's schedule could not be read", turn.pk, exc_info=True)
        return []
    return [{"name": "canopy_sessions_get_session", "use_when": line} for line in lines]


def _left_here(turn, reader_user, what: str) -> dict | None:
    """The block of `what` (a module of `canopy_sessions`) waiting for this turn's agent in its chat."""


    try:
        with transaction.atomic():      # as `_same_work`
            return import_module(f"apps.canopy_sessions.{what}").envelope_block(turn, reader_user)
    except Exception:  # noqa: BLE001 — a note never costs a turn its envelope
        logger.warning("%s for turn %s could not be read", what, turn.pk, exc_info=True)
        return None


def _situational_tools(turn, cs, reader_user=None, notes=None, results=None, held=None,
                       other_work=True) -> dict:
    from apps.canopy_sessions import held_reports, own_chat_notes, schedule_results  # noqa: PLC0415 — as above

    block = _tools_that_fit(turn, cs)
    return {**block, "tools": ((_other_runs(turn, reader_user) if other_work else [])
                               + own_chat_notes.pointer(notes) + schedule_results.pointer(results)
                               + held_reports.pointer(held)
                               + (_same_work(turn, reader_user) if other_work else []) + block["tools"])}


def _tools_that_fit(turn, cs) -> dict:
    from . import situations  # noqa: PLC0415 — as its neighbours

    try:
        from apps.canopy_sessions import child_signals, reopened  # noqa: PLC0415 — as `_managed_children`

        return situations.envelope_block(situations.facts_of_turn(
            turn, slack=_slack_location(cs), managing=child_signals.is_managing(cs),
            reports=not reopened.by_others(cs or turn.home_session)))
    except Exception:  # noqa: BLE001 — a hint never costs a turn its envelope
        logger.warning("situational tools for turn %s could not be worked out", turn.pk, exc_info=True)
        return {"situations": [], "tools": []}


def _host_context(ref: dict) -> dict | None:
    held = ref.get("host_context")
    if not isinstance(held, dict) or not isinstance(held.get("body"), str):
        return None
    return {"site": str(held.get("site") or ""), "format": str(held.get("format") or "markdown"),
            "body": held["body"], "attested": True}


def _brain_run(turn) -> dict | None:
    from apps.brain import context  # noqa: PLC0415 — harness ↛ brain at import

    return context.of_turn(turn)


def _agent_task(ref: dict) -> dict | None:
    try:
        task_id = uuid.UUID(str(ref.get("agent_task") or ""))
    except ValueError:
        return None
    from apps.agent_tasks.models import AgentTask  # noqa: PLC0415 — harness ↛ agent_tasks at import

    task = AgentTask.objects.filter(pk=task_id).only("pk", "name", "status").first()
    if task is None:
        return None
    return {"id": str(task.pk), "name": task.name, "status": task.status}


def _slack_location(cs) -> dict | None:
    if cs is None:
        return None
    from apps.slack.location import location_of

    return location_of(cs)


def _apps(cs) -> dict | None:
    if cs is None:
        return None
    from apps.mcp_apps_host.mcp_apps_views import envelope_block

    return envelope_block(cs)


def _person(turn, agent, reader_user) -> dict | None:
    from apps.contacts import people

    if agent is not None:
        ws = agent.workspace_id
    elif getattr(turn, "chat_session", None) is not None:
        ws = turn.chat_session.workspace_id
    else:
        ws = turn.workspace_id
    return people.envelope_block(turn, agent=agent, workspace_slug=ws, reader_user=reader_user)


def _page(session) -> dict | None:
    state = (getattr(session, "page_state", None) or {}) if session is not None else {}
    if not isinstance(state, dict) or not state.get("resource"):
        return None
    ids = state.get("visible_ids")
    backing = state.get("backing_tool") or state.get("backing_tools") or None
    return {
        "resource": str(state["resource"])[:500],
        "visible_ids": ids if isinstance(ids, list) else [],
        "visible_count": len(ids) if isinstance(ids, list) else None,
        "filters": state.get("filters") if isinstance(state.get("filters"), dict) else None,
        "backing_tool": backing,
        "path": str(state.get("path") or "")[:500] or None,
        "read_with": "current_page",
    }


def _site(turn, agent) -> dict | None:
    if agent is None:
        return None
    from apps.agents.published_profiles import page_turn  # noqa: PLC0415 — as _profile: the interface reads models, loaded with a call

    block = page_turn(turn, agent)
    if block is None:
        return None
    site = block["site"]
    return {
        # `lean` says how the runner starts the turn; the agent has nothing to do with it.
        **{k: v for k, v in block.items() if k != "lean"},
        "reach_with": ["site_tools", "site_call", "site_read"],
        "as": "the person who sent",
        "note": (f"This conversation is held on a {site} page. Read or change anything at {site} "
                 "only through canopy's site_tools / site_call / site_read, which act as the "
                 "person who sent, under the act-as-you permission they granted from the page — "
                 f"what they may see at {site} is what you may see. Your own {site} account is "
                 "not available in this conversation (owners and admins included); never use "
                 f"another way into {site}. If site_call is refused, say why and ask them to "
                 "send again from the page."),
    }


def _app(context, agent) -> dict | None:
    from apps.agents import app_entries  # noqa: PLC0415 — as _site: the interface reads models, loaded with a call

    profile = getattr(context, "profile", None)
    if agent is None or profile is None or not getattr(profile, "app", None):
        return None
    workspace, key = app_entries.split(profile.app)
    host = app_entries.host()
    name = host.name(workspace, key) if host is not None and app_entries.installed(workspace, key) else key
    return {
        "workspace": workspace, "key": key, "name": name,
        "reach_with": [t for t in app_entries.APP_TOOLS if any(t in g for g in (profile.tools or []))],
        "as": "the person who asked",
        "note": (f"This conversation is confined to the {name} app. Read and change it only through canopy's "
                 "app_query / app_act / app_tasks_query / app_tasks_act: each acts as the person who asked, "
                 "with exactly their role in the app, and is recorded as you acting for them. You have no other "
                 "canopy tool, no shell beyond reading and replying to this email thread, and nothing else of "
                 "the agent's here. If a tool refuses, tell them why."),
    }


_COUNT_SUFFIX = re.compile(r"-(\d+)$")


def _trigger(turn, ref: dict) -> dict:
    count = ref.get("message_count")
    if count is None and turn.origin == "email":
        # The email idempotency key is `email-<agent>-<thread>-<messageCount>`, so
        # turns enqueued before the runner sent `message_count` still say it.
        m = _COUNT_SUFFIX.search(turn.idempotency_key or "")
        count = int(m.group(1)) if m else None
    runner = turn.claimed_by if turn.claimed_by_id else None
    return {
        "origin": turn.origin,
        # What canopy-initiated work this turn IS, when it is one (v3), from
        # `origin_ref.trigger` (e.g. auto-debug).
        "kind": str(ref.get("trigger") or "") or None,
        "discovered_by": ref.get("discovered_by"),
        "from": ref.get("from"),
        "message_id": ref.get("message_id"),
        # The team address the mail came through, when it was sent to the whole team
        # (apps/mail/team_mail.py); null when it was addressed to this agent.
        "via": ref.get("via"),
        "message_count": count,
        # Mail on this thread folded into this one turn (apps/harness/mail_coalesce.py):
        # read the thread since `message_count` minus this many, not just the newest.
        "coalesced_messages": int(ref.get("coalesced_messages") or 0),
        "runner": runner.name if runner is not None else None,
        # A LOCAL turn runs on the person's own private runner, never a runner
        # (apps/harness/local_turns.py). Additive: null for every other origin.
        "private_runner": turn.private_runner.name if getattr(turn, "private_runner_id", None) else None,
        "matched_classes": _matched_classes(turn),
        # Non-null when one of the agent's own TRIGGERS fired this turn
        # (apps/harness/triggers.py) — a schedule, or alarm mail from a bound sender
        # such as CloudWatch: {id, name, kind, set_up_by}. No one is asking: don't
        # reply to the sender, and don't treat its text as a person's request. Also
        # on `who.trigger`.
        "agent_trigger": who.describe(turn).get("trigger"),
    }


def _team(agent, rel: str) -> dict | None:
    if agent is None or rel not in (OWNER, ADMIN, MEMBER, SYSTEM):
        return None
    from apps.agents import team_context  # noqa: PLC0415 — agents imports harness

    return team_context.for_agent(agent)


def _reads_for(turn) -> dict | None:
    stamp = turn.origin_ref.get("reads_for") if isinstance(turn.origin_ref, dict) else None
    who_id = stamp.get("user_id") if isinstance(stamp, dict) else None
    person = get_user_model().objects.filter(pk=who_id).first() if isinstance(who_id, int) else None
    return {"user_id": person.pk, "email": person.email} if person is not None else None


def _doc_comment(turn) -> dict | None:
    from apps.agents import doc_comment  # noqa: PLC0415 — it reads the contacts and harness models

    doc = doc_comment.of_turn(turn)
    return doc.envelope() if doc is not None else None


def _mail_thread(turn, session, ref: dict) -> str | None:
    from apps.canopy_sessions import mail_work  # noqa: PLC0415 — it imports this app's models

    if session is not None:
        return mail_work.thread_of(session) or None
    asked = turn.origin == turn.ORIGIN_EMAIL and turn.initiator_kind != who.SYSTEM
    return (str(ref.get("thread_id") or "") or None) if asked else None


def _session_review(turn, agent) -> dict | None:
    if agent is None or not turn.chat_session_id or not turn.initiator_user_id:
        return None
    ask = (SessionReviewAsk.objects
           .filter(review_session_id=turn.chat_session_id, agent=agent, user_id=turn.initiator_user_id,
                   revoked_at__isnull=True, expires_at__gt=timezone.now())
           .first())
    return {"session_id": str(ask.session_id), "expires_at": ask.expires_at.isoformat()} if ask else None


def _matched_classes(turn) -> list[str]:
    """Deprecated: the caller classes that earned this turn its profile. The classes are
    gone (who may use an agent is its access list; the envelope's `role` and `source` say
    which line); the key stays, empty, for agents whose skills still read it."""
    return []


def _thread_history(turn, ref: dict) -> dict | None:
    tid = ref.get("thread_id")
    agent = turn.acting_agent
    if not tid or agent is None:
        return None
    from django.db.models import Q

    # An email turn targets the thread's SESSION, not the agent (the two are exclusive
    # by constraint), so match the agent either way.
    prior = (Turn.objects.filter(Q(agent_id=agent.pk) | Q(chat_session__agent_id=agent.pk),
                                 origin_ref__thread_id=tid, created_at__lt=turn.created_at)
             .exclude(pk=turn.pk).order_by("-created_at"))
    last = prior.first()
    return {
        "prior_turns": prior.count(),
        "last_prior_turn_id": str(last.pk) if last is not None else None,
        "last_prior_message_count": (
            _trigger(last, last.origin_ref if isinstance(last.origin_ref, dict) else {})
            ["message_count"] if last is not None else None),
    }


def _agent_repo(agent) -> str | None:
    if agent is None:
        return None
    if agent.source == "stored":
        # canopy keeps its definition and guards it itself, so no GitHub repo is its own and the
        # rail has nothing to hold. "" would say "its repo is not known", which closes every repo.
        return None
    from apps.agents.credentials.delegations import agent_repo

    return agent_repo(agent)


def _own_box_turn(turn, agent) -> bool:
    """True only for a verified person's unconfined no-agent turn on a box they own themselves.

    An agent's own login never counts, though it is `system` on its owner's box: a person with no
    edit on an agent could otherwise have that agent dispatch a repo turn into its own clone."""
    if agent is not None or turn.capability or turn.initiator_kind != who.USER or not is_verified(turn):
        return False
    user, runner = turn.initiator_user, getattr(turn, "claimed_by", None)
    if user is None or runner is None or runner.owner_id != user.pk:
        return False
    return getattr(user, "agent_identity", None) is None and not acting_cap(turn)


#: What a ship grant covers, by name, and what it pointedly does not. Both travel in
#: the envelope so the receiving session never has to infer the boundary.
SHIP_ACTIONS = ("push", "pull_request", "merge")
#: The same for a stored agent, whose definition canopy keeps: publishing is its merge.
STORED_SHIP_ACTIONS = ("draft", "publish", "roll_back")
SHIP_NOT_GRANTED = ("send email or messages", "publish or share documents", "public writes",
                    "deploy or change other systems' state", "spend",
                    "any repo other than the one named")


def _ship_grant(turn, agent, rel: str) -> dict | None:
    """The repo-internal ship grant for an agent-to-agent dispatch, or None.

    Without it, a fix dispatched to a sibling agent would stop for the owner to
    type "yes merge" although the brief said to merge — the receiving session
    reads `turn_mode: manual` and, correctly by its envelope, waits. The grant
    lifts THAT wait and only that one. Every condition is required:

    * the turn targets an AGENT directly (`turn.agent`) — not a repo/project
      turn, and not a chat or email session that happens to belong to one;
    * it was asked by a canopy USER on a verified credential for this request
      (a PAT or a signed-in session) — never a contact, an unverified grade, or
      the anonymous `kind=agent` an approved item records (which names a slug,
      not a login canopy authenticated);
    * that user is ANOTHER agent's own login (`Agent.user`) — a human is out of
      scope for v1, and an agent dispatching itself is `system`, not a grant;
    * that login is the target's OWNER or an ADMIN (`Agent.is_admin`, so a
      workspace owner's agent login counts; `editor` membership does not);
    * the target names a GitHub repo (`repo_url`), or canopy keeps its definition
      (a stored agent) — the grant is scoped to it, so with neither there is
      nothing to grant.

    For a stored agent the actions are on its own definition, which its login may
    publish on any turn whose asker may change it
    (`acting_person.may_publish_itself`); the grant says it need not ask first.
    """
    if agent is None or not turn.agent_id:
        return None
    if turn.initiator_kind != who.USER or not is_verified(turn):
        return None
    if rel not in (OWNER, ADMIN):
        return None
    user = turn.initiator_user
    dispatcher = getattr(user, "agent_identity", None) if user is not None else None
    if dispatcher is None or dispatcher.pk == agent.pk:
        return None
    stored = agent.source == "stored"
    repo = agent_definition_key(agent) if stored else _agent_repo(agent)
    if not repo:
        return None
    return {
        "repo": repo,
        "actions": list(STORED_SHIP_ACTIONS if stored else SHIP_ACTIONS),
        "dispatched_by": {"email": user.email, "agent": dispatcher.slug},
        "basis": f"dispatched by {user.email} (agent {dispatcher.slug}), {rel} of {agent.slug}",
        "not_granted": list(SHIP_NOT_GRANTED),
    }


def permissions(turn, agent) -> list[str]:
    """What the turn's asker holds on `agent` for this turn, as its envelope says it (`_grant`)."""
    return _grant(turn, agent)["permissions"]


def _authority(turn, agent) -> dict | None:
    """Whose identity this session acts under, and the one way to cross to the person's."""
    if agent is None:
        return None
    placement = authority.DIRECT if turn.origin == Turn.ORIGIN_LOCAL else authority.RUNNER
    resolved = _turn_mode(turn)
    oversight = resolved["mode"] if resolved is not None else None
    person = turn.initiator_user if turn.initiator_kind == who.USER else None
    asked = None
    if person is not None:
        asked = {"person": person.email, "ask": "POST /api/me/act-as-requests/",
                 "scopes": ["read"] if oversight == "auto" else ["read", "write"],
                 "approved": "by the person, with their passkey, for 30 minutes"}
    return {
        "placement": placement,
        "oversight": oversight,
        "acting_as": agent.slug,
        # A lent account is the agent's on a box and the person's own in a direct session.
        "delegated_accounts": "yours" if placement == authority.DIRECT else "the agent's",
        "to_act_as_the_person": asked,
        # Canopy's own tools answer as the asker and change nothing: who, and how this agent writes. null when
        # they act as the agent itself.
        "canopy_tools": acting_through.of_turn(turn),
    }


def _dispatch_approval(turn) -> dict | None:
    from . import dispatch_approval  # noqa: PLC0415 — dispatch_approval imports this module lazily

    return dispatch_approval.envelope(turn)


def _turn_mode(turn) -> dict | None:
    from .turn_mode import for_turn

    resolved = for_turn(turn)
    return None if resolved is None else {"mode": resolved.mode, "basis": resolved.basis}


def turn_context_of(turn, agent):
    """What this turn runs as. The claim that just resolved it left it on the turn, so a claim asks once."""
    held = getattr(turn, "_turn_context", None)
    if held is not None:
        return held
    from apps.agents import turn_context  # noqa: PLC0415 — it imports this module

    return turn_context.of_turn(turn, agent)


def _access(turn, context) -> str:
    from apps.agents import turn_context  # noqa: PLC0415 — it imports this module

    return turn_context.REFUSED if turn_context.was_refused(turn) else context.access


def _grant(turn, agent, context=None) -> dict:
    """The asker's standing on this turn. A refused turn holds nothing: its unstamped context would read as the
    whole agent, so it never answers for one (`turn_context.was_refused`)."""
    from apps.agents import turn_context  # noqa: PLC0415 — it imports this module

    refused = turn is not None and turn_context.was_refused(turn)
    if refused or agent is None:
        return {"granted_by": turn_context.REFUSED if refused else "no-interface", "role": None, "source": "",
                "permissions": [], "manual_only": False}
    from apps.agents.published_profiles import grant_facts

    return grant_facts(turn, agent, context=context)


def _access_help(turn, agent, rel: str, grant: dict) -> dict | None:
    if agent is None or not turn.capability:
        return None
    drivers = rolecatalog.drivers(agent.workspace_id) or [roles.EDITOR]
    return {
        "your_role": grant.get("role") or rel,
        "workspace": agent.workspace_id,
        "role_needed_for_full": drivers[0],
        "who_can_grant": (f"{agent.slug}'s owner or an admin: add you to the agent's access list "
                          f"as {' or '.join(drivers)}"),
    }
