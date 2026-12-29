"""Which MODE a turn runs in: `manual` (outbound waits for a person) or `auto`.

`manual` / `auto`, the ladder below, and who may ask for which are defined in
`docs/architecture/access.md`; the person-side half (who may request `auto`,
whose turns are capped to manual) is `apps/agents/turn_context.resolve_turn_context`.

Mode is a decision about the AGENT, never about the box. Which runner takes the
work is routing (`RunnerAssignment`); whether the agent may act on it without
asking first is a turn-mode rule (`TurnModeRule`): `eva / email / beth@… → auto`.
Neither names the other, so changing one never needs rights over the other.

The standing ladder, most specific first: the rule for this channel AND this
person, the rule for this person on any channel, the rule for this channel and
anyone, then `Agent.turn_mode` (`resolve`).

**An `auto` that names a person needs a verified message.** Auto on a forged
`From:` would hand whoever forged Beth's address an agent that sends without
review. So a person's `auto` applies only when `caller_context.is_verified(turn)`
holds for THIS message; otherwise the turn runs MANUAL and the basis says why.
Not "fall through to the agent's mode": the rule was written about Beth, and a
message that may not be Beth is exactly the case to slow down on. A `manual`
rule is always honoured — lowering autonomy is safe from anyone.

A channel rule (`actor=""`) makes no claim about who sent it, so it needs no
verification: `email → auto` means what the agent-wide switch already means.

**A dispatch may ask for a mode, and that request is the top rung.** An admin
who sends an agent work names the posture for THAT turn (`TurnIn.turn_mode`,
stamped as `Turn.requested_turn_mode`), above every rule and the agent's own
switch — the rules are standing policy about a channel, the request is a
decision about this one piece of work. Same philosophy as the rules: `manual`
is honoured from anyone who may enqueue; `auto` only from the agent's owner or
an admin (`Agent.is_admin`, which counts workspace owners), and that is checked
twice — at enqueue (403) and again here, at every claim, so an admin revoked
while the turn sat queued gets manual, with the basis saying why. A dispatch that
carries a person's approval (`dispatch_approval`) asks `auto` as that person when
they are an admin, so the same rung and the same re-check decide it; its basis
names the approval.

**An editor line may cap its turns to manual.** A person whose access-list lines
give `write` runs the agent's full profile, but when every line that gives them
`write` is marked `manual_only`, the turn is manual whatever a rule or the agent's
switch says, and its basis says why: acting outbound unreviewed is for the agent's
owner and admins (`editor_cap`). A line not marked `manual_only` sets no cap.
Decided at every claim (`turn_context.for_turn`), so editing the line, or making
the person an admin while the turn is queued, takes effect. The same holds for a
turn canopy starts on someone's behalf: a schedule's occurrence is bounded by its
creator, so a schedule is not a way around the cap.

**A session keeps the mode it started in, judged under today's rules**: a later turn
in the same session (the owner's reply to a dispatch waiting for approval, say) takes
the mode of the session's first claimed turn instead of being judged afresh, so a
"yes merge it" in a chat that started manual never turns the session auto. But the
first turn's mode is re-judged on every later turn from the rules as they are NOW
(`session_started_manual`): the session stays manual only while its first turn would
still be manual. So an owner who changes a turn-mode rule, the agent's switch, a
dispatch's trigger or an editor line's `manual_only` reaches every open session from
its next turn, and the basis says which rule holds the session manual. A direct turn
on a person's own machine (`local`) is the one exception: its manual is that person's
choice for their own session (`local_turns.mode_for`), not a standing rule, so it
carries as it was stamped. One-directional, so it can never raise autonomy: a session
that started auto still runs each later turn through the rungs below, so an editor or
an unverified sender posting into it stays manual. The carried manual stays RAISABLE
by an admission `auto` rule when the turn's own rungs give the standing posture, the
message is verified and the caller is not confined (`_carried`): the session's posture
is kept, but which box may answer it is the admission rule's.

**A follow-up runs no less reviewed than the turn it follows** (`held_to`): the turn canopy
starts when an act-as request is approved is manual when the asking turn was, whatever a rule
says by the time it is claimed.

`resolve` is pure given `load_rules`' answer: the claim loads the rules once for
every agent it considers, and any other reader (the envelope) loads them itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import actors
from .models import Turn

MANUAL, AUTO = "manual", "auto"
MODES = (MANUAL, AUTO)


@dataclass(frozen=True)
class Resolved:
    mode: str
    # Human-readable, repeated by the agent in its turn opening.
    basis: str
    # True only for the agent's STANDING posture (a turn-mode rule or the agent's
    # switch). An admission `auto` rule may raise that; never a mode someone held
    # back: an editor's cap, a dispatch that asked for manual, auto withheld from
    # an unverified message, or a session that started manual (unless `_carried`
    # clears it for a verified, unconfined turn whose own posture is raisable).
    raisable: bool = field(default=False, compare=False)


def _rule_label(source: str, actor: str) -> str:
    return f"rule {source or 'any channel'}/{actor or 'anyone'}"


def load_rules(agent_ids) -> dict:
    """(agent id, source, actor) -> mode, for every turn-mode rule of these agents."""
    from .models import TurnModeRule

    return {
        (agent_id, source, actor): mode
        for agent_id, source, actor, mode in TurnModeRule.objects.filter(agent_id__in=list(agent_ids))
        .values_list("agent_id", "source", "actor", "turn_mode")
    }


def resolve(*, agent, origin: str, actor: str, verified: bool, rules: dict) -> Resolved:
    """The standing mode for one (agent, origin, actor), given `load_rules`."""
    ladder = [(origin, actor), ("", actor)] if actor else []
    ladder.append((origin, ""))
    for source, who_ in ladder:
        mode = rules.get((agent.id, source, who_))
        if mode not in MODES:
            continue
        label = _rule_label(source, who_)
        if mode == AUTO and who_ and not verified:
            return Resolved(MANUAL, f"{label}: auto withheld, message not verified")
        return Resolved(mode, label, raisable=True)
    mode = agent.turn_mode if agent.turn_mode in MODES else MANUAL
    return Resolved(mode, "agent", raisable=True)


def requested(turn, agent) -> Resolved | None:
    """The dispatcher's requested mode for an agent turn, or None if it asked for none."""
    mode = getattr(turn, "requested_turn_mode", "") or ""
    if mode not in MODES or agent is None or not turn.agent_id:
        return None
    user = turn.requested_turn_mode_by if turn.requested_turn_mode_by_id else None
    if user is None:
        who_ = "a deleted user"
        if mode == AUTO:
            return Resolved(MANUAL, f"dispatch by {who_}: auto withheld, requester gone")
        return Resolved(MANUAL, f"dispatch by {who_}")
    from apps.workspaces import role_cap

    from .caller_context import acting_cap, relationship_for_user

    cap = acting_cap(turn) if turn.initiator_user_id == user.pk else ""
    role_cap.apply(user, cap)
    label = f"dispatch by {user.email} ({relationship_for_user(user, agent)})"
    from . import dispatch_approval  # noqa: PLC0415 — dispatch_approval imports models

    carried = dispatch_approval.of_turn(turn)
    if carried is not None and carried.get("user_id") == user.pk:
        label = (f"{user.email}'s approval, carried from turn {carried.get('parent_turn', '')} "
                 f"({relationship_for_user(user, agent)})")
    if mode == AUTO and not agent.is_admin(user):
        return Resolved(MANUAL, f"{label}: auto withheld, not an admin of {agent.slug}")
    return Resolved(mode, label)


def editor_cap(turn, agent) -> Resolved | None:
    """MANUAL for a turn started by an editor whose access-list line says `manual_only`
    (docs/architecture/access.md), or for one canopy started
    on behalf of such a person (`_accountable_cap`), else None."""
    if getattr(turn, "initiator_user_id", None) is None:
        return None
    from . import initiator as who

    if turn.initiator_kind == who.SYSTEM:
        return _accountable_cap(turn, agent)
    from apps.agents import turn_context

    # The claim's own answer when it holds one (`claim._resolve_now`), else the rules as they are now.
    context = getattr(turn, "_claim_context", None) or turn_context.for_turn(turn, agent)
    if not context.review.manual_only:
        return None
    email = turn.initiator_user.email if turn.initiator_user is not None else "a member"
    return Resolved(MANUAL, f"editor {email}: manual — outbound needs an admin of {agent.slug}")


def _accountable_cap(turn, agent) -> Resolved | None:
    """The editor cap for a turn CANOPY started on someone's behalf — a schedule
    firing (or run now, or a one-off) for its creator, a drill for whoever ran it.

    `turn_context.resolve_turn_context` gives a SYSTEM turn the agent's whole profile and no cap,
    which is right for canopy itself but let an editor launder their work into
    `auto`: create a schedule, and every occurrence ran as SYSTEM, past the cap
    their own dispatch would hit. So the turn is bounded by the person recorded
    as accountable (`initiator.system(accountable=...)`): unless they are an
    admin of the agent, or the agent's own login (`Agent.user` is the agent
    itself), it runs manual. No accountable person (a schedule whose creator is
    unknown) keeps the SYSTEM posture, as before."""
    user = turn.initiator_user
    if user is None or agent.is_own_login(user):
        return None
    if agent.is_admin(user):
        return None
    via = (turn.initiator_via or "canopy").split(":", 1)[0]
    return Resolved(MANUAL, f"{via} for {user.email}: manual — {user.email} is not an "
                            f"admin of {agent.slug}")


def trigger_posture(turn, agent) -> Resolved | None:
    """The mode a TRIGGER asks for its own turns (`AgentSchedule.turn_mode`), or None
    when it asks none ("" — the rungs below decide, bounded by its creator).

    Like a dispatch's request: `manual` is always honoured; `auto` only while the
    person accountable for the trigger (`triggers.accountable`, its creator) is an
    admin of the agent — re-checked at every claim, so a creator demoted while the
    turn sat queued gets manual, and the basis says why. Read from the turn's
    `origin_ref` (a mail trigger's turn is a session turn, which carries no
    `requested_turn_mode`), and only for a turn canopy started (SYSTEM)."""
    from . import initiator as who  # noqa: PLC0415 — initiator -> agents -> access -> turn_mode
    from . import triggers  # noqa: PLC0415 — triggers -> initiator, as above

    if getattr(turn, "initiator_kind", "") != who.SYSTEM:
        return None
    trigger = triggers.of_turn(turn)
    if trigger is None or trigger.agent_id != agent.pk or trigger.turn_mode not in MODES:
        return None
    label = f"trigger “{trigger.name}”"
    if trigger.turn_mode == MANUAL:
        return Resolved(MANUAL, f"{label}: manual")
    user = triggers.accountable(trigger)
    if user is None or not agent.is_admin(user):
        email = getattr(user, "email", None) or "nobody"
        return Resolved(MANUAL, f"{label}: auto withheld, {email} is not an admin of {agent.slug}")
    return Resolved(AUTO, f"{label}: auto, set up by {user.email}")


STARTED_MANUAL = "session started manual"


def session_started_manual(turn, agent=None, rules: dict | None = None) -> Resolved | None:
    """MANUAL when the first claimed turn of `turn`'s session was manual AND would still be
    manual under today's rules, else None.

    Only manual carries forward: an auto start never raises a later turn past what its own
    sender may have (module note). A turn shares a session through `chat_session` (a reply;
    an agent's own run there has it as `canopy_session`) or through the agent + Claude session id a runner recorded it under (a dispatch re-run).
    The first turn is re-judged by its own rungs (`_own_posture`) on every call, so an
    owner's rule change reaches an open session from its next turn; a direct (`local`) first
    turn carries its stamp, being its person's own choice."""
    from django.db.models import Q

    same = Q()
    if turn.chat_session_id:
        same |= Q(chat_session_id=turn.chat_session_id) | Q(canopy_session_id=turn.chat_session_id)
        binding = getattr(turn.chat_session, "runner_binding", None)
        key = getattr(binding, "session_key", "") or ""
        if key and turn.chat_session.agent_id:
            same |= Q(agent_id=turn.chat_session.agent_id, session_key=key)
    if turn.agent_id and turn.session_key:
        same |= Q(agent_id=turn.agent_id, session_key=turn.session_key)
    if not same:
        return None
    first = (
        Turn.objects.filter(same).exclude(pk=turn.pk).exclude(turn_mode="")
        .order_by("created_at").first()
    )
    if first is None or first.turn_mode != MANUAL:
        return None
    if first.origin == Turn.ORIGIN_LOCAL:
        return Resolved(MANUAL, f"{STARTED_MANUAL} (a direct turn: {first.turn_mode_basis or 'manual'})")
    agent = agent or first.acting_agent
    if agent is None:
        return Resolved(MANUAL, STARTED_MANUAL)
    today = _own_posture(first, agent, rules)
    if today.mode != MANUAL:
        return None  # an owner changed what held it manual: the session follows the rules now
    return Resolved(MANUAL, f"{STARTED_MANUAL} ({today.basis}); a change to that rule "
                            f"applies from the session's next turn")


def for_turn(turn, rules: dict | None = None, *, fresh: bool = False) -> Resolved | None:
    """The mode for a turn, or None for one with no agent (a project turn).

    Reads the claim-time stamp when there is one, so a rule edited mid-turn does
    not change the posture of work already under way. Otherwise resolves live —
    loading the rules when the caller has not (an envelope read of a queued turn).
    `fresh=True` is the claim path: a turn whose lease expired comes back QUEUED
    still carrying its last stamp, and the new claim must decide again.
    """
    if turn.turn_mode and not fresh:
        return Resolved(turn.turn_mode, turn.turn_mode_basis or "")
    agent = turn.acting_agent
    if agent is None:
        return None
    if rules is None:
        rules = load_rules([agent.id])
    started = session_started_manual(turn, agent, rules)
    if started is not None:
        return _carried(started, turn, agent, rules)
    return _own_posture(turn, agent, rules)


def _carried(started: Resolved, turn, agent, rules: dict | None) -> Resolved:
    """A session that started manual keeps this turn manual. That manual is still
    RAISABLE by an admission `auto` rule when nothing about THIS turn holds it back:
    its own rungs resolve to the agent's standing posture, the message is verified,
    and the sender is not confined (read mode or a host site). Otherwise a thread first handled on a laptop in manual is
    claimed by a cloud runner in manual, where nobody can approve its reply, and the
    turn ends `done` having sent nothing."""
    if getattr(turn, "capability", ""):
        return started
    from .caller_context import is_verified

    if not is_verified(turn):
        return started
    if not _own_posture(turn, agent, rules).raisable:
        return started
    return Resolved(MANUAL, started.basis, raisable=True)


def _rule_source(turn) -> str:
    """The source whose rules a turn answers to. Mail to an address anybody may write to
    (`mailbox_trigger`) is mail, though a trigger started its turn: a rule that lets the agent's
    own schedules run through must not let a stranger's mail."""
    from . import triggers  # noqa: PLC0415 — triggers -> initiator, as in `trigger_posture`

    # Read off the turn, not the trigger: deleting the trigger must not change it.
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    by_mail = (turn.origin == Turn.ORIGIN_CANOPY_SCHEDULER and ref.get("trigger_kind") == triggers.MAILBOX
               and (turn.initiator_via or "").startswith(f"{triggers.VIA}:"))
    return Turn.ORIGIN_EMAIL if by_mail else turn.origin


#: `Turn.origin_ref` key: the reviewed (manual) turn whose follow-up this is (`approvals.act_as_news`). A copy a
#: caller writes only lowers its own turn.
HELD_TO = "held_to_mode_of"


def held_to(turn) -> Resolved | None:
    """MANUAL for a turn canopy started to go on with what a manual turn asked for: whatever the rules say when it is
    claimed, it runs no less reviewed than that one did. Not raisable, so no admission rule lifts it either."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if not ref.get(HELD_TO):
        return None
    return Resolved(MANUAL, f"goes on with an act-as request turn {ref[HELD_TO]} made under review: manual")


def _own_posture(turn, agent, rules: dict | None) -> Resolved:
    """The ladder below the session rung: what holds it to an earlier turn's review, a dispatch's request, a
    trigger's, the editor cap, then the turn-mode rules and the agent's switch."""
    held = held_to(turn)
    if held is not None:
        return held
    asked = requested(turn, agent)
    if asked is not None:
        return asked
    triggered = trigger_posture(turn, agent)
    if triggered is not None:
        return triggered
    capped = editor_cap(turn, agent)
    if capped is not None:
        return capped
    if rules is None:
        rules = load_rules([agent.id])
    from .caller_context import is_verified

    return resolve(
        agent=agent, origin=_rule_source(turn), actor=actors.actor_of(turn),
        verified=is_verified(turn), rules=rules,
    )
