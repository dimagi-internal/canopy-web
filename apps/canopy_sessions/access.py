"""Who may see, and who may act in, a chat session. THE authority.

Every surface asks here: the REST list and by-id reads, every REST write, the
chat socket, attachments, the bulk/maintenance tools, and the push that links
to a chat. Nothing else decides. `tests/test_session_acl.py` pins that the
socket and REST agree for every session shape, and that nothing but an
explicit action creates a `SessionParticipant` row.

The rule, whole — a session is visible to the people who were IN the
conversation where it happened, plus whoever they explicitly add; never to
someone merely for being in the same workspace:

* **Tenant first.** You must be a member of the session's workspace. Always —
  a participant removed from the workspace loses the session with it, the
  same as every other tenant surface in canopy. Which workspace that is — the
  filing rule for a new runner session, and moving one — is `filing.py`.
* **Then one of the legs** (`visible_session_q`): you created it; you were
  made a participant; it is a runner-discovered session on a box YOU OWN (a
  laptop session is its owner's alone); it is the own thread of an agent you
  run; its person is in LEARNING MODE (`CoachingOptIn`) and you are one of their
  coaches (`CoachingRole`, leg 5) or an owner or admin of the workspace it lives in
  or of the agent it was with (leg 8) — read-only, never a sensitive one; or
  you administer the runner it sits on (`RunnerAdmin`, read-only, so a box
  can be emptied — `may_move`). A workspace role reads nobody's sessions by
  itself: only a person in learning mode is read.
* **Reach** — a request made with an agent turn's caller token reads as the asker, but
  only as far as `turn_reach` says: that conversation and sessions with that agent, and
  for a one-session review only that conversation and that session (`limit_reach`).
* **Writing** (sending, answering, stopping, archiving, page actions,
  attachments) needs a role of owner or editor. A `viewer` participant reads.
* **Sharing** — adding or removing a participant — is the OWNER's: the
  creator, the owner of the box a discovered session runs on, or for an
  agent's own thread the agent's admins. Only someone already in the
  workspace can be added; anyone may remove themselves.
* **Pulling** — asking a runner to stream a session live (`attach`) or to ship
  its history (`backfill`) — is `may_pull`: someone who may write in it, or
  the owner of the box it runs on. Canopy only ever reads what a machine
  already SENT; it reaches down to a laptop only when its owner, or someone
  they explicitly added, asks. A reviewer, a runner admin and any agent login
  read the stored rows and nothing more.

The audience per channel is tabled in `docs/architecture/access-sessions-and-people.md`
§ Who can see a session.

A contact is a different principal with a disjoint predicate
(`contact_session_q`) and never reaches these helpers.

Why one module:

It lives in its own module because the two, written by hand at two
sites, disagree in both directions:

* **by-id was too loose.** `_session_or_404` gated on workspace membership
  alone, so any co-tenant holding a session UUID could read a conversation the
  list already refused to show them.
* **the list was wrong about *why*.** It granted co-tenant visibility to
  anything with a `RunnerBinding` — but a *web* session acquires a binding the
  moment a runner picks it up, so a private chat silently became co-tenant
  readable as soon as it started running. `origin` is the property that
  actually distinguishes "nobody in-app created this" from "someone did".
* **the socket had a third rule.** `participants.can_access` admitted ANY
  workspace member and auto-joined them as an editor, so one socket open turned
  a chat REST hid from you into a durable participant grant — and REST then
  honoured it. It also made the chat page 404 on its first REST read and work
  on reload, because the socket, opened in parallel, granted what
  REST had just refused.

This is the same shape of guard `apps/harness/services.py` uses for
claim-vs-schedule after those two hand-written predicates drifted
(`tests/test_claim_schedule_parity.py`): share the predicate, then assert the
two callers agree, so a re-divergence fails CI instead of production.

A runner-DISCOVERED session has no `created_by` and no participant row
(`harness/session_sync.py`, `Session.objects.create(..., origin=ORIGIN_RUNNER)`).
It belongs to the person whose box it runs on (`runner_binding__runner__owner`):
their machine, their Claude login, their conversation. Sharing one is an
explicit act — a participant row its owner adds — never a consequence of
being in the same workspace, and never something an agent login inherits.
A box with no owner gives the leg to nobody (it fails closed).
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.db.models import Exists, F, Q
from django.utils import timezone

from apps.harness import runner_requirements as rr
from apps.harness import runners, sensitivity
from apps.harness.models import Runner, Turn
from apps.harness.session_ownership import MANAGED

from . import channel_bindings, staleness
from .models import (
    BRAIN_RUN_METADATA_KEY,
    REVIEW_METADATA_KEY,
    CoachingOptIn,
    CoachingRole,
    RunnerBinding,
    Session,
    SessionParticipant,
    SessionReviewAsk,
)

#: On a request's user: the `Reach` an agent turn's caller token holds its reads to (`limit_reach`).
REACH_ATTR = "_canopy_session_reach"


@dataclass(frozen=True)
class Reach:
    """How far one request may read, whatever its user's legs would allow: the sessions in `q`,
    and for a turn in no conversation, its own (`turn_id`) and those of `agent_id`, if any."""

    q: Q
    agent_id: int | None = None
    turn_id: str = ""


#: A request that should be held to a reach and has none it can show: it reads nothing.
NO_REACH = Reach(Q(pk__in=[]))


def is_review_conversation(session) -> bool:
    """A chat opened by asking an agent to review one session. Everything in it runs in the
    `published_profiles.SESSION_REVIEW` profile, because what it read stays in its context."""
    return session is not None and REVIEW_METADATA_KEY in (session.metadata or {})


def is_brain_conversation(session) -> bool:
    """A chat that is one run of a brain learning feature (`apps.brain.runs`): no other turn reads it, and
    what it learns from comes only through `brain_read`."""
    return session is not None and BRAIN_RUN_METADATA_KEY in (session.metadata or {})


def live_review_ask(conversation_id, *, user_id):
    """The live ask this conversation was opened by, made by `user_id`, or None."""
    if not conversation_id or not user_id:
        return None
    return (SessionReviewAsk.objects
            .filter(review_session_id=conversation_id, user_id=user_id, revoked_at__isnull=True,
                    expires_at__gt=timezone.now())
            .first())


def turn_conversation(turn):
    """The chat session `turn` belongs to: its own, or the one its `origin_ref` names."""
    if turn.chat_session_id:
        return turn.chat_session
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    named = ref.get("chat_session_id")
    return Session.objects.filter(pk=named).first() if named else None


def turn_reach(turn) -> Reach | None:
    """How far a caller token on `turn` reads, as the asker. None when it is not an agent's
    turn: a repo chat's token is the person's own tool.

    An agent turn acts FOR someone who gave it no act-as-you permission, so it reads their
    sessions only as far as this agent is already in them: its own conversation and sessions
    with this agent. Their laptop sessions and their chats with other agents take an act-as
    grant (`canopy:act-as-you`) or a review grant on the agent's own login. A review
    conversation reads itself and the one session its live ask names, nothing else."""
    agent = turn.acting_agent
    if agent is None:
        return None
    conversation = turn_conversation(turn)
    own = Q(pk=conversation.pk) if conversation is not None else Q(pk__in=[])
    turn_id = str(turn.pk)
    if is_brain_conversation(conversation):
        return Reach(own, turn_id=turn_id)         # its own conversation; what it reads comes through the brain
    if is_review_conversation(conversation):
        ask = live_review_ask(conversation.pk, user_id=turn.initiator_user_id)
        return Reach(own | Q(pk=ask.session_id) if ask is not None else own, turn_id=turn_id)
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this module

    if turn_asker.limit_of(turn) is not None:
        return Reach(own, turn_id=turn_id)     # held to one person, whom its agent's own login reads (`reach_of`)
    return Reach(own | Q(agent_id=agent.pk), agent_id=agent.pk, turn_id=turn_id)


def limit_reach(user, reach: Reach | None) -> None:
    """Hold `user` (this request's) to `reach`. Only ever narrows."""
    if user is not None and reach is not None:
        setattr(user, REACH_ATTR, reach)


def reach_of(user) -> Reach | None:
    """The reach this request is held to, or None when it is not. A caller token's, or for an
    agent's login inside a turn held to one person (`turn_asker.limit_of`), that person's
    own sessions, its own conversation and its own turn: not the agent's other work, nor a
    channel's or a chat it was let into, whichever text in that person's session asks."""
    reach = getattr(user, REACH_ATTR, None)
    if reach is not None:
        return reach
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this module

    stand = turn_asker.standing(user)
    if stand is None or stand.limited_to is None:
        return None
    own = Q(pk=stand.conversation_id) if stand.conversation_id else Q(pk__in=[])
    return Reach(own | sessions_of_q([stand.limited_to]), turn_id=stand.turn_id)


def turn_in_reach(user, turn) -> bool:
    """Whether the reach this request is held to, if any, covers `turn`. One in a conversation is
    that conversation's: its chat FK, or the one its `origin_ref` names. One in none is its own,
    or its agent's when the reach has one. Any other is out, so this fails closed."""
    reach = reach_of(user)
    if reach is None:
        return True
    conversation = turn_conversation(turn)
    if conversation is not None:
        return Session.objects.filter(pk=conversation.pk).filter(reach.q).exists()
    if reach.turn_id and str(turn.pk) == reach.turn_id:
        return True
    agent = turn.acting_agent
    return reach.agent_id is not None and agent is not None and agent.pk == reach.agent_id


_legs_once: contextvars.ContextVar[dict | None] = contextvars.ContextVar("session_legs_once", default=None)


@contextmanager
def read_once() -> Iterator[None]:
    """Inside the block, `visible_session_q` builds each caller's rule once. For a READ-ONLY
    route that asks it many times (the user-level list asks once per organisation, then
    again for the rows it marks): each build reads the caller's agents, coaching and
    learning-mode standing afresh. Nothing is written inside such a route, so nothing the
    rule reads can change under it; any other route builds it per call, as before. Nests:
    an inner block reuses the outer one's."""
    if _legs_once.get() is not None:
        yield
        return
    token = _legs_once.set({})
    try:
        yield
    finally:
        _legs_once.reset(token)


def once(key, build):
    """`build()` once per `key` inside `read_once`; every call outside one. For any
    answer a read-only route asks again and again of the same caller or session."""
    memo = _legs_once.get()
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    return memo[key]


def visible_session_q(user, *, brain: bool = False) -> Q:
    """`_visible_session_q`, built once per caller inside `read_once`."""
    memo = _legs_once.get()
    uid = getattr(user, "pk", None)
    if memo is None or uid is None:
        return _visible_session_q(user, brain=brain)
    key = (uid, brain)
    if key not in memo:
        memo[key] = _visible_session_q(user, brain=brain)
    return memo[key]


def _visible_session_q(user, *, brain: bool = False) -> Q:
    """Sessions `user` may read, *within a workspace they already belong to*.

    Tenancy is a separate and prior gate (`_visible_slugs`) — this narrows
    inside it and must never be used as the only check.

    Nine ways in, the seventh the brain's (`_brain_project_q`, inert until its rollout gate):

    1. you created it;
    2. you were made a participant — `SessionParticipant` is what "multiplayer"
       means here, and its docstring already calls itself "the authority for
       access and role";
    3. it is a runner-discovered session (no creator) on a box YOU OWN
       (`_box_owner_q`): a laptop session is its owner's, not the tenant's.
       An agent's turn on that box is included — a box runs an agent only if
       its owner administers the agent (`runner_may_hold_agent`), so that adds
       no one leg 4 does not already have, and it keeps a person's own emdash
       session in an agent's repo theirs;
    4. it is a runner-origin session of an agent YOU RUN, meaning an admin in
       `Agent.is_admin`'s sense: its owner, an owner of its workspace, or an
       explicit `AgentAdmin`. An agent's own work with no creator (an email
       thread, an alarm it picked up) belongs to the people operating that
       agent. Without this leg such a session is readable by nobody, and a
       push for it taps through to a 404.
       "Owner" alone was not enough: on labs every agent's `owner` is null, so
       it matched no one. The agent's admins, not the whole tenant. The
       agent's OWN login also reads its own work (`_own_work_q`: no creator,
       its agent) — read-only, no pull; never a conversation a person started
       with it, which has a creator.
       4b. a CONTACT's conversation with an agent YOU RUN (`_contact_conversation_q`):
       read-only, and a sensitive one stays sealed to its own people.
    5. you are a COACH of the session's person (`_coach_q`): they opted into coaching
       (a live `CoachingOptIn`, the person's own act, naming no agent), and you hold a
       `CoachingRole` covering the workspace the session lives in, held by the agent whose own
       login asks (coaching is an agent's role; no person is a coach). Their sessions are the ones they created and the
       runner-discovered sessions on a box they own that are not an agent's own work
       (`sessions_of_q`). Never a sensitive one (a session carrying any runner requirement
       is left out, `_not_sensitive_q`, failing closed), never a contact's, never words
       the person deleted. The coach reads only inside a running turn of its own and only as that
       turn answers to someone (`review_grantors`). Another agent, a plain member, or an admin who holds no
       role gains nothing; revoking the opt-in or the role drops the next read.
    7. (the brain's) the session is tied to a project you may read and everyone whose words are in it
       agreed to project learning (`brain.readers.project_q`): read-only, redacted, stored rows, never
       a pull; only in a workspace with "Learning reads" on (`brain.learning_reads`).
    6. you administer the runner it is bound to (`RunnerAdmin`, an explicit
       per-box grant its owner made) and it is a runner-discovered session
       (`_runner_admin_q`). READ-ONLY (`role_for` gives a viewer) and no pull
       (`may_pull`): it exists so the person trusted with a box can see what is
       on it and move it off (`may_move`, `transfer-all`), not to work in it.
    8. its person is in LEARNING MODE (`_learning_mode_q`: a live `CoachingOptIn`, their act or an
       owner's for them, held to where their learning consent allows coaching) and you are, as
       yourself, an owner or admin of the workspace it lives in (`perms.LEARNING_READ`, inherited
       from above) or an admin of the agent it was with (`Agent.is_admin`'s sense). The same "their
       sessions" as leg 5 (`sessions_of_q`), the same exclusions (never sensitive, never a contact's,
       never deleted words, never one taken out of learning), read-only and never a pull. Never an
       agent's login: an agent reads a learning-mode person only as a coach (leg 5).
    9. it is a `managed` child an agent's turn spawned, and you are that agent's own login
       (`_managed_child_q`): an editor, so the parent can drive it and close it
       (`ownership.py`). A `handoff` child gives the agent nothing beyond the other legs.

    **Leg 7 is opt-in, per surface (`brain=True`).** Every other caller (turn content, attachments,
    the chat socket, exports, Slack, people, push, a turn's reach) reads every leg but 7, so a
    surface added later fails closed. Only a surface that serves no words, or runs them through
    `transcript_read.brain_redacted` (scrubbed and recorded), passes `brain=True`: the session list
    and search, `GET /{id}`, its scroll-back and human inputs, and the brain's own project listing.

    **Known consequence — an orphaned session becomes invisible.**
    `Session.created_by` is `on_delete=SET_NULL`, so deleting a user leaves
    their web sessions with no creator and no participant; a laptop whose owner
    is gone leaves its sessions with no box owner. They stay in the database and
    remain reachable through the admin, but they drop out of the API for
    everyone. Losing them from a list is the cheaper mistake than handing a
    departed colleague's conversations to every co-tenant.
    """
    legs = (_own_legs_q(user) | _brain_project_q(user)) if brain else _own_legs_q(user)
    reach = reach_of(user)
    return legs if reach is None else legs & reach.q


def _own_legs_q(user) -> Q:
    """Legs 1 to 6, 8 and 9: the sessions of people, boxes, agents, coaching and learning mode. The brain's project leg
    (`_brain_project_q`) is the seventh and is kept apart, so `read_through_brain_only` can ask whether
    it was the ONLY way in. Built once per caller inside `read_once`."""
    uid = getattr(user, "pk", None)
    if uid is None:
        return _build_own_legs_q(user)
    return once(("own_legs", uid), lambda: _build_own_legs_q(user))


def _build_own_legs_q(user) -> Q:
    return (
        Q(created_by=user)
        | Q(participants__user=user)
        | _box_owner_q(user)
        | (Q(origin=Session.ORIGIN_RUNNER) & _agent_admin_q(user))
        | _contact_conversation_q(user)
        | _own_work_q(user)
        | _coach_q(user)
        | _runner_admin_q(user)
        | _learning_mode_q(user)
        | _managed_child_q(user)
    )


def _managed_child_q(user) -> Q:
    """Leg 9: a `managed` child session an agent's turn spawned is read (and driven:
    `role_for` gives an editor) by that agent's own login, so it can see the work through
    and close it (`ownership.py`). Never a `handoff` child: that is the person's."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    return Q(ownership=MANAGED, owner_agent__isnull=False, owner_agent__user=user)


def is_managing_agent(user, session) -> bool:
    """Whether `user` is the login of the agent whose turn spawned this `managed` child."""
    return bool(getattr(user, "is_authenticated", False) and session.ownership == MANAGED
                and session.owner_agent_id and session.owner_agent.user_id == user.pk)


def _brain_project_q(user) -> Q:
    """Leg 7: a session tied to a project, readable by that project's readers, read-only and redacted,
    when everyone whose words are in it agreed (`apps.brain.readers.project_q`). Inert for a session whose
    workspace has "Learning reads" off (`brain.learning_reads`). Never `may_pull`, never a write: `role_for` gives it a
    viewer, the role every read-only leg gets. A person reading as themselves only: never a request
    held to a reach (an agent turn's caller token, a turn scoped to one grantor), and never an agent's
    login (`readers.project_q`); an agent reads a project's sessions through a brain run.

    Built once per caller inside `read_once`, like `_own_legs_q`: building it reads every live
    consent, every workspace and the consenting people's roles and judges them in Python, and a
    list asked it for the rule and again for its brain-only marks (prod: ~100 ms a build)."""
    from apps.brain import learning_reads, readers  # noqa: PLC0415 — brain imports this module

    if not learning_reads.any_on() or reach_of(user) is not None:
        return Q(pk__in=[])
    uid = getattr(user, "pk", None)
    if uid is None:
        return readers.project_q(user)
    return once(("brain_project", uid), lambda: readers.project_q(user))


def read_through_brain_only(user, session) -> bool:
    """Whether the brain's project leg is the ONLY thing that lets `user` read `session`: such a read is
    redacted (`transcript_read.readable_window`) and recorded. False while no workspace has "Learning reads"
    on, so this costs one read while the brain reads nothing."""
    from apps.brain import learning_reads  # noqa: PLC0415 — brain imports this module

    if session is None or not learning_reads.any_on() or not getattr(user, "is_authenticated", False):
        return False
    return session.pk in brain_only_ids(user, [session.pk])


def brain_only_ids(user, session_ids) -> set:
    """`read_through_brain_only` for a whole page, in two queries: which of `session_ids` `user` reads
    ONLY through the brain's project leg. Asked once per request by a list, never per row. Empty while
    no workspace has "Learning reads" on."""
    from apps.brain import learning_reads  # noqa: PLC0415 — brain imports this module

    ids = {i for i in session_ids if i}
    if not ids or not learning_reads.any_on() or not getattr(user, "is_authenticated", False):
        return set()
    own = set(Session.objects.filter(pk__in=ids).filter(_own_legs_q(user)).values_list("pk", flat=True))
    rest = ids - own
    if not rest:
        return set()
    return set(Session.objects.filter(pk__in=rest).filter(_brain_project_q(user)).values_list("pk", flat=True))


def _discovered_q() -> Q:
    """A runner-discovered session: runner-origin, nobody in-app created it."""
    return Q(origin=Session.ORIGIN_RUNNER, created_by__isnull=True)


def _own_work_q(user) -> Q:
    """Leg 4's other half: an agent's own login reads the agent's own work."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    return _discovered_q() & Q(agent__isnull=False, agent__user=user)


def _box_owner_q(user) -> Q:
    """Leg 3: runner-discovered sessions on a box `user` owns.

    The binding's live `runner` FK first. A session that has fallen off its
    box's report has that FK cleared, so it is recovered by the binding's `host`
    — the same identity the report loop and `filing._runner_owned_by` recover it
    by (never a blank host, which any un-heartbeated runner shares). Without it a
    laptop's finished sessions would vanish from their own owner."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    hosts = Runner.objects.filter(owner=user).exclude(host="").values("host")
    return _discovered_q() & (
        Q(runner_binding__runner__owner=user)
        | Q(runner_binding__runner__isnull=True, runner_binding__host__in=hosts)
    )


def _runner_admin_q(user) -> Q:
    """Leg 6: runner-discovered sessions on a box `user` was made an admin of."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    return _discovered_q() & Q(runner_binding__runner__admins__user=user)


def is_box_owner(user, session) -> bool:
    """Whether `session` is a runner-discovered session on a box `user` owns —
    leg 3, for one row already in hand."""
    if not getattr(user, "is_authenticated", False):
        return False
    if session.origin != Session.ORIGIN_RUNNER or session.created_by_id is not None:
        return False
    binding = _binding(session)
    if binding is None:
        return False
    if binding.runner_id is not None:
        return binding.runner.owner_id is not None and binding.runner.owner_id == user.pk
    if not binding.host:
        return False
    return Runner.objects.filter(host=binding.host, owner=user).exists()


def _binding(session):
    try:
        return session.runner_binding
    except RunnerBinding.DoesNotExist:
        return None


def sessions_of_q(user_ids) -> Q:
    """A person's OWN sessions, for `user_ids` (ids or a subquery of them): the
    chats they started, and the runner-discovered sessions on a box they own that
    are not an agent's own work. Narrows; grants nothing by itself."""
    return (Q(created_by_id__in=user_ids)
            | Q(origin=Session.ORIGIN_RUNNER, created_by__isnull=True, agent__isnull=True,
                runner_binding__runner__owner_id__in=user_ids))


def is_own_session(user, session) -> bool:
    """`sessions_of_q` for one row already in hand: `user` started it, or it is a
    runner-discovered session on their box that is not an agent's own work."""
    if not getattr(user, "is_authenticated", False):
        return False
    if session.created_by_id is not None:
        return session.created_by_id == user.pk
    if session.origin != Session.ORIGIN_RUNNER or session.agent_id is not None:
        return False
    binding = _binding(session)
    return binding is not None and binding.runner_id is not None and binding.runner.owner_id == user.pk


#: How far up `parent_session` `started_by_you_among` walks.
MAX_LINEAGE_DEPTH = 32


def _scheduled_by_q(user) -> Q:
    """Sessions driven by a schedule `user` set up: a turn canopy's scheduler fired
    (`schedule_turns.schedule_initiator` records the schedule's creator as the turn's
    `initiator_user`)."""
    return Q(Exists(staleness.driving_turns().filter(
        origin=Turn.ORIGIN_CANOPY_SCHEDULER, initiator_user=user)))


def _mailed_by_q(user) -> Q:
    """Sessions driven by an email `user` sent an agent: the thread's anchor session
    and the one the work runs in. Neither has a `created_by`."""
    return Q(created_by__isnull=True) & Q(Exists(staleness.driving_turns().filter(
        origin=Turn.ORIGIN_EMAIL, initiator_user=user)))


def _typed_on_your_box_q(user) -> Q:
    """Sessions `user` typed straight into an agent's repo on a box
    they own: runner-discovered, filed as the agent's (`session_sync.session_home`
    files a task in an agent's repo under that agent), started by no canopy login,
    and driven by no turn anyone else started (a canopy turn fired by an email,
    an alarm or another person). Nobody but the box's owner types into it, so it
    is theirs to the "Started by me" filter while it stays the agent's to read.
    A readiness check is canopy's, though its turn names the person who pressed the
    button as accountable for it (`drills.start_drill`)."""
    from apps.harness import drills  # noqa: PLC0415 — drills reaches harness services

    others = staleness.driving_turns().filter(~Q(initiator_user=user) | drills.drill_turn_q())
    return Q(origin=Session.ORIGIN_RUNNER, created_by__isnull=True, agent__isnull=False,
             runner_binding__runner__owner=user) & ~Q(Exists(others))


def started_by_you_among(user, sessions) -> set:
    """The pks among `sessions` that `user` started: their own (`is_own_session`),
    one they typed into an agent's repo on their own box (`_typed_on_your_box_q`),
    one a schedule of theirs fired (`_scheduled_by_q`), one an email of theirs started
    (`_mailed_by_q`), or one dispatched from any —
    an agent created it under its own login, so `created_by` is the agent, but
    `parent_session` leads back to the chat they typed in or the scheduled run they
    set up. One small query per level of nesting to read the parents, then ONE that
    judges every row and ancestor (it was five per level: 13 of a list's 54 queries).

    A DISPLAY rule for the "Started by me" filter, never an access one: it grants
    nothing, which is why it is not folded into `sessions_of_q` (review grants and
    coaching read that)."""
    if not getattr(user, "is_authenticated", False):
        return set()
    mine = {s.pk for s in sessions if is_own_session(user, s)}
    rest = [s for s in sessions if s.pk not in mine]
    if not rest:
        return mine
    parent = {s.pk: s.parent_session_id for s in rest}  # session -> its parent, as far up as the walk goes
    level = {p for p in parent.values() if p} - parent.keys()
    for _ in range(MAX_LINEAGE_DEPTH):
        if not level:
            break
        above = dict(Session.objects.filter(pk__in=level).values_list("pk", "parent_session_id"))
        parent.update({pk: above.get(pk) for pk in level})
        level = {p for p in above.values() if p} - parent.keys()
    theirs = set(Session.objects.filter(pk__in=list(parent)).filter(
        sessions_of_q([user.pk]) | _typed_on_your_box_q(user) | _scheduled_by_q(user) | _mailed_by_q(user),
    ).values_list("pk", flat=True))
    for s in rest:
        at, seen = s.pk, set()
        while at and at not in seen and len(seen) <= MAX_LINEAGE_DEPTH:
            if at in theirs:
                mine.add(s.pk)
                break
            seen.add(at)
            at = parent.get(at)
    return mine


def _not_sensitive_q() -> Q:
    """Sessions that are certainly not sensitive: no runner requirement at all.
    `sensitivity.is_sensitive` reads the same key; any value there (even one that
    would parse as harmless) is left out, so a new flag fails closed."""
    return ~Q(metadata__has_key=rr.METADATA_KEY)


def coach_scope(user) -> set[str]:
    """The workspaces `user` coaches: every live `CoachingRole` held by the agent whose own login `user`
    is, each covering its workspace and everything below it. Empty for anyone else, every person
    included. Membership is the caller's tenant gate."""
    if not getattr(user, "is_authenticated", False):
        return set()
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as `_tenant_slugs`

    roots = set(CoachingRole.objects.filter(revoked_at__isnull=True)
                .filter(agent__user=user).values_list("workspace_id", flat=True))
    return roots | wsvc.descendant_slugs(roots) if roots else set()


def review_grantors(user):
    """THE rule for who a coach may read, in one place: the opt-ins `user`'s request may use.

    `user` is a coach (`coach_scope`), and an opt-in counts only for people who are members of a
    workspace the coach covers. Then:

    * the coach (always an agent) must make the request INSIDE a running turn of that agent (`turn_asker.standing`,
      worked out from the turn's server-side record, never from anything the agent sends). Then:
      - a turn a person asked for (verified, or the person an agent was started for) reads the sessions
        of THAT person alone, "coach me" is me only, so only their own opt-in counts;
      - a turn canopy started on a PERSON's account (a schedule, an agent task's follow-up) answers to
        that person, as if they had asked: whoever may create it chose its prompt;
      - a turn nobody asked for (a schedule or trigger no person owns, or a dispatch from such a turn:
        the server stamps `unattended_dispatch`) sees every opt-in in scope, which is what the coaching
        sweep needs, and reads none of their sessions (`_coach_q`) unless it was dispatched for one of
        them (`turn_asker.READS_FOR`), when both the roster and the reads are that one person;
      - a turn that goes on with one of those (`turn_asker.LIMITED_TO`) reads what its own asker gives it by the
        rules here, and of that only that one person's;
      - a turn asked by an administrator of the agent reads every opt-in in scope: they run it for all
        it serves (`Agent.is_admin`);
      - no turn at all (a stored token, a session, a socket, a finished, confined or unverified-asker
        turn, or a dispatch from a turn like those) reads nobody's: it cannot show whom it answers to.

    Returns a `CoachingOptIn` queryset (user ids via `.values("user_id")`). The coach's roster of who
    enrolled (`granted-to-me`) is this same queryset."""
    from apps.agents.models import Agent  # noqa: PLC0415 — access imports nothing of agents at load
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this module
    from apps.workspaces.models import WorkspaceMembership  # noqa: PLC0415 — as `_tenant_slugs`

    scope = coach_scope(user)
    if not scope:
        return CoachingOptIn.objects.none()
    in_scope = WorkspaceMembership.objects.filter(workspace_id__in=scope).values("user_id")
    grants = CoachingOptIn.objects.filter(revoked_at__isnull=True, user_id__in=in_scope)
    if not Agent.objects.filter(user=user).exists():
        return grants.none()                            # coaching is an agent's role: no person reads this way
    stand = turn_asker.standing(user)
    if stand is None:
        return grants.none()
    if stand.limited_to is not None:
        grants = grants.filter(user_id=stand.limited_to)     # and, below, only if whoever it answers to may read them
    if stand.unattended or stand.operator:
        return grants
    return grants.filter(user_id=stand.person_id)


def _coach_q(user) -> Q:
    """Leg 5: the sessions of the people `review_grantors` allows this request to read, in the
    workspaces the coach covers. Empty for anyone else, and for an agent turn nobody asked that names no
    one opt-in: it holds the roster and no transcript, so a dispatch from an older plugin, with no scope,
    reads nothing. Never a session whose words were deleted, a contact's, or a sensitive one."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    from apps.agents.models import Agent  # noqa: PLC0415 — access imports nothing of agents at load
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this module

    if Agent.objects.filter(user=user).exists():
        stand = turn_asker.standing(user)
        if stand is not None and stand.unattended and stand.reads_for is None:
            return Q(pk__in=[])
    scope = coach_scope(user)
    if not scope:
        return Q(pk__in=[])
    return (_grantors_sessions_q(review_grantors(user).values_list("user_id", flat=True), scope)
            & Q(contact__isnull=True, content_deleted_at__isnull=True) & _not_sensitive_q()
            & ~Q(pk__in=removed_from_learning()))


def _grantors_sessions_q(grantor_ids, scope) -> Q:
    """The grantors' own sessions in the workspaces the coach covers, each person held to what their learning
    consent allows coaching (`brain.eligibility.coaching_allows`): the workspaces it covers, less any a standing
    rule of theirs denies to coaching. Coaching is the `individual` class; a person who narrowed it narrowed
    coaching too."""
    from apps.brain.eligibility import coaching_allows  # noqa: PLC0415 — brain imports this module
    from apps.brain.models import LearningConsent  # noqa: PLC0415 — brain imports this module

    ids = list(grantor_ids)
    if not ids:
        return Q(pk__in=[])
    scoped = {c.user_id: c for c in LearningConsent.objects.filter(revoked_at__isnull=True, user_id__in=ids)
              if c.workspaces or c.standing_rules}
    q = sessions_of_q([i for i in ids if i not in scoped]) & Q(workspace_id__in=scope)
    for uid, consent in scoped.items():
        within = {ws for ws in scope if coaching_allows(consent, ws)}
        if within:
            q |= sessions_of_q([uid]) & Q(workspace_id__in=within)
    return q


def _learning_mode_q(user) -> Q:
    """Leg 8: the sessions of people in learning mode, for the owners and admins of the workspace each lives in
    (here or above: `perms.LEARNING_READ`) and the admins of the agent each was with (`_agent_admin_q`). Only
    people in a workspace `user` is in; each person held to where their learning consent allows coaching
    (`_grantors_sessions_q`). Empty for an agent's login, and for anyone who administers nothing."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    from apps.agents.models import Agent  # noqa: PLC0415 — access imports nothing of agents at load
    from apps.workspaces import permissions as perms  # noqa: PLC0415 — as `_agent_admin_q`
    from apps.workspaces.models import WorkspaceMembership  # noqa: PLC0415 — as `review_grantors`

    if Agent.objects.filter(user=user).exists():
        return Q(pk__in=[])
    tenant = _tenant_slugs(user)
    admin_of = perms.slugs_with(user, perms.LEARNING_READ, within=tenant)
    runs_agents = Agent.objects.filter(Q(owner=user) | Q(admin_grants__user=user)).exists()
    if not admin_of and not runs_agents:
        return Q(pk__in=[])
    in_tenant = WorkspaceMembership.objects.filter(workspace_id__in=tenant).values("user_id")
    ids = list(CoachingOptIn.objects.filter(revoked_at__isnull=True, user_id__in=in_tenant)
               .values_list("user_id", flat=True))
    if not ids:
        return Q(pk__in=[])
    q = _grantors_sessions_q(ids, admin_of) if admin_of else Q(pk__in=[])
    q |= _grantors_sessions_q(ids, tenant) & Q(agent__isnull=False) & _agent_admin_q(user)
    return (q & Q(contact__isnull=True, content_deleted_at__isnull=True) & _not_sensitive_q()
            & ~Q(pk__in=removed_from_learning()))


def _removed_sources():
    """Sources someone in them took out of learning (`brain.consent.exclude`), and those about another organisation's
    things (`brain.elsewhere`)."""
    from apps.brain.models import BrainSource, SourceExclusion  # noqa: PLC0415 — brain imports this module

    return BrainSource.objects.filter(session__isnull=False).filter(
        Q(elsewhere=True) | Q(pk__in=SourceExclusion.objects.values("source_id")))


def removed_from_learning():
    """Sessions unavailable to every learning read, coaching and learning mode included: someone in them took them out
    (for as long as the exclusion stands), or they are about another organisation's things."""
    return _removed_sources().values("session_id")


def is_removed_from_learning(session) -> bool:
    """`removed_from_learning` for one session in hand."""
    return _removed_sources().filter(session_id=session.pk).exists()


def direct_turn_is_sensitive(turn) -> bool:
    """A direct turn is sensitive by its own chain (`sensitivity.is_sensitive`) or by its Claude
    session belonging to a sensitive conversation (`claude_session_is_sensitive`): either fails closed."""
    return sensitivity.is_sensitive(turn) or sensitivity.claude_session_is_sensitive(turn.session_key)


def included_direct_turn_ids(turns) -> set:
    """The pks among `turns` (direct turns) whose person included them in coaching: a live `CoachingInclusion`
    held by the turn's own initiator on the turn itself, or on any turn of the same SESSION, which is one Claude
    session (`session_key`, non-empty) with one agent, started by that same person. So a session the person
    switched on covers every part of it, including one resumed after they switched it on; another person's turn
    with a colliding `session_key`, or another agent's, never is. Grants nothing by itself."""
    from .models import CoachingInclusion  # noqa: PLC0415 — beside the other coaching models

    turns = [t for t in turns if t.initiator_user_id]
    if not turns:
        return set()
    keys = {t.session_key for t in turns if t.session_key}
    rows = (CoachingInclusion.objects
            .filter(revoked_at__isnull=True, user_id__in={t.initiator_user_id for t in turns},
                    turn__initiator_user_id=F("user_id"), turn__origin=Turn.ORIGIN_LOCAL)
            .filter(Q(turn_id__in=[t.pk for t in turns]) | Q(turn__session_key__in=keys))
            .values_list("user_id", "turn_id", "turn__agent_id", "turn__session_key"))
    own, sessions = set(), set()
    for uid, tid, agent_id, key in rows:
        own.add((uid, tid))
        if key:
            sessions.add((uid, agent_id, key))
    return {t.pk for t in turns
            if (t.initiator_user_id, t.pk) in own
            or (t.session_key and (t.initiator_user_id, t.agent_id, t.session_key) in sessions)}


def coach_readable_direct_turns(user, turns) -> list:
    """The coaching leg for DIRECT turns, kept apart from every session leg: which of `turns` the coach
    `user` may read now. A direct turn (`Turn.ORIGIN_LOCAL`, a person's own Claude Code session that used an
    agent) is never a `Session`, so no session leg reaches it; this is the only way a coach does, and only
    for a turn its person included, one by one. ALL must hold:

    * it is a direct turn (`ORIGIN_LOCAL`) of an agent, with a person as initiator, in no chat and raised
      from no task;
    * that person included its SESSION (`included_direct_turn_ids`: a live `CoachingInclusion` of theirs on it
      or on any turn of the same Claude session with the same agent, so a part resumed later is covered;
      their own act, and nothing is included by default);
    * `user` is a coach (`coach_scope`) and the agent's workspace is in that scope;
    * that person is among `review_grantors(user)`, so every asker rule there holds unchanged (inside a
      running turn of the coach, answering to that person, or dispatched for them with `reads_for`; an
      admin's turn, for any grantor), and a turn nobody asked for that names no one reads none (as `_coach_q`);
    * their learning consent allows coaching in that workspace (`brain.eligibility.coaching_allows`);
    * its conversation, if it has one, was not taken out of learning and its words were not deleted;
    * it is not sensitive (`direct_turn_is_sensitive`).

    Read-only: the routes that serve a turn's content (`harness.turn_access.can_read_turn_log`) are the only
    callers, and the tenant gate before them still applies."""
    turns = [t for t in turns
             if t.origin == Turn.ORIGIN_LOCAL and t.agent_id and t.initiator_user_id
             and not t.chat_session_id and not t.raised_from_task_id]
    if not turns or not getattr(user, "is_authenticated", False):
        return []
    from apps.agents.models import Agent  # noqa: PLC0415 — access imports nothing of agents at load
    from apps.brain.eligibility import coaching_allows  # noqa: PLC0415 — brain imports this module
    from apps.brain.models import LearningConsent  # noqa: PLC0415 — brain imports this module
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this module

    if not Agent.objects.filter(user=user).exists():
        return []
    stand = turn_asker.standing(user)
    if stand is None or (stand.unattended and stand.reads_for is None):
        return []
    scope = coach_scope(user)
    if not scope:
        return []
    grantors = set(review_grantors(user).values_list("user_id", flat=True))
    turns = [t for t in turns if t.initiator_user_id in grantors and t.agent.workspace_id in scope]
    if not turns:
        return []
    included = included_direct_turn_ids(turns)
    turns = [t for t in turns if t.pk in included]
    if not turns:
        return []
    consents = {c.user_id: c for c in LearningConsent.objects.filter(
        revoked_at__isnull=True, user_id__in={t.initiator_user_id for t in turns})}
    turns = [t for t in turns if coaching_allows(consents.get(t.initiator_user_id), t.agent.workspace_id)]
    conversations = {t.canopy_session_id for t in turns if t.canopy_session_id}
    if conversations:
        out = set(Session.objects.filter(pk__in=conversations).filter(
            Q(content_deleted_at__isnull=False) | Q(pk__in=removed_from_learning())).values_list("pk", flat=True))
        turns = [t for t in turns if t.canopy_session_id not in out]
    return [t for t in turns if not direct_turn_is_sensitive(t)]


def coach_reads_direct_turn(user, turn) -> bool:
    """`coach_readable_direct_turns` for one turn in hand."""
    return bool(coach_readable_direct_turns(user, [turn]))


def _agent_admin_q(user) -> Q:
    """Sessions whose agent `user` is an admin of. The same three ways in as
    `Agent.is_admin`; `tests/test_session_acl.py` checks the two agree.

    The workspace-owner leg asks `workspaces.services`, the one module allowed
    to answer "what is this user's role here?". The explicit-grant leg needs
    no membership check of its own, because every caller of this predicate
    applies the tenant gate first."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    from apps.workspaces import permissions as perms

    owned = perms.slugs_with(user, perms.OWN)
    return (Q(agent__owner=user)
            | Q(agent__admin_grants__user=user)
            | Q(agent__isnull=False, agent__workspace_id__in=owned))


def _contact_conversation_q(user) -> Q:
    """Leg 4b: a CONTACT's conversation with an agent `user` administers (its owner, an
    owner of its workspace, or an explicit `AgentAdmin`, as in leg 4).

    The people operating an agent read what it says to the people outside the
    workspace it talks to (a Connect Worker over a host site), so a wrong or missing
    answer can be seen and fixed. Read-only: `role_for` gives a viewer, so nobody
    types into a contact's conversation, shares it or adds people to it. A
    SENSITIVE one stays sealed the usual way (`sensitivity.is_sensitive`): its
    words reach only its own people, and an admin sees that it exists.
    Contacts still read only their own (`contact_session_q`), and coaching,
    the brain and `owns_words` still leave contacts' conversations out."""
    return Q(contact__isnull=False, agent__isnull=False) & _agent_admin_q(user)


def contact_session_q(contact) -> Q:
    """Sessions a CONTACT may read: their own, and only their own.

    Deliberately not a leg of `visible_session_q`. The two predicates are
    disjoint by construction — that one reads `created_by` and participation,
    this one reads `contact` — so a contact cannot appear in a user's list and a
    user's conversation cannot appear in a contact's, without either predicate
    having to remember the other exists.

    There is no participation leg and no tenant leg. A contact is not a member
    (`apps/contacts/models.py`), so "everyone in the workspace" is not a set
    they belong to, and a co-tenant notion of visibility would be exactly the
    grant the Contact model exists to withhold.
    """
    return Q(contact=contact)


_WRITE_ROLES = frozenset({SessionParticipant.OWNER, SessionParticipant.EDITOR})


def _tenant_slugs(user) -> set:
    from apps.workspaces import services as wsvc

    return set(wsvc.user_workspace_slugs(user))


def readable_sessions(user, *, workspace_slugs=None, brain: bool = False, among: Q | None = None):
    """Every session `user` may read — the tenant gate AND the legs, and the brain's
    project leg too with `brain=True` (`visible_session_q`: only a surface that scrubs).

    `workspace_slugs` narrows further (a pinned `/api/w/{ws}/` route); it can
    never widen past the caller's own workspaces. `among` narrows it too: a condition on the
    session itself (`status`) the caller filters by anyway, put inside the rule so the legs are
    judged for those sessions and not for every one a workspace ever held.
    """
    if not getattr(user, "is_authenticated", False):
        return Session.objects.none()
    slugs = _tenant_slugs(user)
    if workspace_slugs is not None:
        slugs &= set(workspace_slugs)
    legs = Session.objects.filter(tenant_q(user, slugs)).filter(visible_session_q(user, brain=brain))
    if among is not None:
        legs = legs.filter(among)
    # A semi-join, not the legs' joins plus DISTINCT: the legs OR across participants,
    # bindings and agents, so joined in place one session came back once per matching
    # row and DISTINCT ran over every column a caller annotates — the session list's
    # correlated subqueries (opening, last message, state, driving turn) were computed
    # for each duplicate, then compared. Here each session is one row, matched by id.
    return Session.objects.filter(pk__in=legs.values("pk"))


def tenant_q(user, slugs) -> Q:
    """`readable_sessions`' tenant gate alone: the sessions of these workspaces, and of a guest's apps.
    NOT a read rule: it says nothing about who may read them. For a list that asks whether an
    organisation holds any session at all before it builds the whole rule for it, and that names the
    gate beside the rule, so the database narrows by workspace before it judges the rest."""
    return Q(workspace_id__in=slugs) | _guest_app_q(user)


def _guest_app_q(user) -> Q:
    """The one tenant leg a GUEST has (docs/architecture/access.md § App members): conversations held in an app their
    scope names (`metadata.workspace_app`, server-stamped from that app's chat panel), in the workspace they are
    a guest of. Still narrowed by the legs (`visible_session_q`): their own, or one they were added to. Nothing
    for anyone who is not a guest anywhere."""
    from apps.agents import app_entries  # noqa: PLC0415 — access imports nothing of agents at load
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as `_tenant_slugs`

    q = Q(pk__in=[])
    for workspace, scope in wsvc.guest_scopes(user).items():
        for key in (scope or {}).get("apps") or {}:
            q |= Q(workspace_id=workspace,
                   **{f"metadata__{app_entries.WORKSPACE_APP_KEY}": app_entries.stamp_of(workspace, key)})
    return q


def readable_ids(user, session_ids, *, brain: bool = False) -> set:
    """Which of `session_ids` `user` may read — `can_read` for a whole list, in
    one query. The same predicate (`readable_sessions`), so it cannot disagree
    with `can_read`; it exists because a page of turns asked once per row."""
    ids = {i for i in session_ids if i}
    if not ids or not getattr(user, "is_authenticated", False):
        return set()
    return set(readable_sessions(user, brain=brain).filter(pk__in=ids).values_list("pk", flat=True))


def mark_listed_readable(user, sessions) -> list:
    """`sessions`, a page the session list read through `readable_sessions(user, brain=True)` and
    marked brain-only (`session_row.mark_brain_only`), each told whether `user` reads it without
    the brain's leg: every row that is not brain-only. Exact, not a guess: the list's rule is
    `readable_ids`' rule plus leg 7, inside a subset of the same workspaces, and brain-only means
    no other leg matched. The page's write and move checks (`writable_ids`, `movable_ids`) read
    this instead of building the whole rule again, which on prod was the list's slowest query.
    Never call it on rows read any other way."""
    rows = list(sessions)
    for s in rows:
        s._readable_by = (user.pk, not getattr(s, "_brain_only", False))
    return rows


def _readable_among(user, sessions) -> set:
    """`readable_ids` for these session objects: the list's marks (`mark_listed_readable`) when
    every row carries one for `user`, else the query."""
    marks = [getattr(s, "_readable_by", None) for s in sessions]
    if marks and all(m is not None and m[0] == user.pk for m in marks):
        return {s.pk for s, m in zip(sessions, marks) if m[1]}
    return readable_ids(user, [s.pk for s in sessions])


def can_read(user, session, *, brain: bool = False) -> bool:
    """Whether `user` may read `session`'s words as they are: every leg but 7. With `brain=True`, the
    brain's project leg too, for a surface that serves the words scrubbed (`visible_session_q`)."""
    if session is None or not getattr(user, "is_authenticated", False):
        return False
    return readable_sessions(user, brain=brain).filter(pk=session.pk).exists()


def role_for(user, session, *, brain: bool = False) -> str | None:
    """The caller's EFFECTIVE role in this session, or None if they cannot read it.

    The HIGHER of two sources. The first is what the rule gives you: the creator
    is the owner, the agent's admins own the agent's own thread, the owner of
    the box a discovered session runs on owns it, and the read-only legs (a
    coach's review grant, a runner admin) give a viewer. The second is an explicit
    participant row, which is how someone is made a viewer or an editor of
    somebody else's chat. A row can raise you but never demote what the rule
    already gives you. An auto-join row would make an agent's owner a mere "editor"
    of their own agent's thread, unable to share it.

    Without `brain`, None for a reader whose only way in is the brain's project leg: every write,
    share, pull and the chat socket ask this, so that leg never acts. With it, such a reader is a viewer.
    """
    if not can_read(user, session, brain=brain):
        return None
    ranks = {SessionParticipant.VIEWER: 0, SessionParticipant.EDITOR: 1, SessionParticipant.OWNER: 2}
    row = (SessionParticipant.objects.filter(session=session, user=user)
           .values_list("role", flat=True).first())
    if session.created_by_id == user.pk:
        derived = SessionParticipant.OWNER
    elif session.contact_id is not None:
        # A contact's conversation (leg 4b): the agent's admins read it, nobody drives it.
        derived = SessionParticipant.VIEWER
    # An agent's own thread has no creator; the agent's admins stand in for one
    # (leg 4), so there is somebody who can share it.
    elif session.created_by_id is None and session.agent_id and session.agent.is_admin(user):
        derived = SessionParticipant.OWNER
    elif is_box_owner(user, session):
        # Runner-discovered, on YOUR box: your laptop, your conversation. You
        # work in it and decide who else is in it.
        derived = SessionParticipant.OWNER
    elif is_managing_agent(user, session):
        # Leg 9: the parent agent drives the managed child it spawned, and closes it.
        derived = SessionParticipant.EDITOR
    elif session.origin == Session.ORIGIN_RUNNER and session.created_by_id is None:
        # Seen through a read-only leg (a coach's review grant, a runner admin,
        # an agent's own login on its own work):
        # they read what is stored. Typing into it would be typing into somebody
        # else's live session; a participant row is the only way to be let in.
        derived = SessionParticipant.VIEWER
    else:
        derived = None  # a web chat you did not create: only a row gets you in
    if derived is not None and row is None and session.created_by_id != user.pk:
        # A SENSITIVE conversation's words are sealed to its own people: a leg that
        # lets someone see it exists (an agent's admin, the owner of the box a
        # discovered one runs on) does not make them able to drive, share or copy
        # it — they read its metadata. Only being in it does
        # (`sensitivity.is_conversation_person`: its creator, or a participant row).
        if sensitivity.is_sensitive(session):
            derived = SessionParticipant.VIEWER
    candidates = [r for r in (row, derived) if r in ranks]
    return max(candidates, key=ranks.__getitem__) if candidates else SessionParticipant.VIEWER


def can_share(user, session) -> bool:
    """Only an owner decides who else is in the conversation, and nobody joins one
    whose words were deleted."""
    if is_content_deleted(session):
        return False
    return role_for(user, session) == SessionParticipant.OWNER


def can_add_people(user, session) -> bool:
    """May `user` bring someone new into this conversation?

    Its owner (`can_share`), and the owner of the agent it is with (`Agent.owner`,
    not its admins) when they are already in it: the person answerable for an
    agent can bring a colleague, or another agent, into a conversation they are
    part of. Only that — it reads nothing they could not already read, owns
    nothing, and changes or removes nobody (`can_share` stays the chat owner's).
    Never a contact's conversation, nor a sensitive one: adding someone to that
    hands them its key, which stays with the conversation's owner."""
    if can_share(user, session):
        return True
    if session is None or not session.agent_id or session.contact_id is not None:
        return False
    agent = session.agent
    if agent.owner_id is None or agent.owner_id != user.pk or not agent.is_admin(user):
        return False
    return (can_read(user, session) and sensitivity.is_conversation_person(session, user=user)
            and not sensitivity.is_sensitive(session))


def can_write(user, session) -> bool:
    # A session whose words were deleted takes no more, from anyone: this is every
    # REST write (`_session_or_404`) and the socket's drafts and sends.
    if is_content_deleted(session):
        return False
    return role_for(user, session) in _WRITE_ROLES


def writable_ids(user, sessions) -> set:
    """`can_write` for many sessions at once: the pks of `sessions` `user` may act in.

    The same legs as `role_for`, read once for the page instead of once per row
    (`tests/test_session_writable_ids.py` holds the two to the same answer): the
    creator; a participant row of owner or editor; and, with no creator and no
    contact, the agent's admins (leg 4) and the owner of the box it was discovered
    on (leg 3), which a SENSITIVE session gives only to someone already in it."""
    rows = [s for s in sessions if not is_content_deleted(s)]
    if not rows or not getattr(user, "is_authenticated", False):
        return set()
    pks = [s.pk for s in rows]
    readable = _readable_among(user, rows)
    in_it = dict(SessionParticipant.objects.filter(session_id__in=pks, user=user)
                 .values_list("session_id", "role"))
    derived = set(
        Session.objects.filter(pk__in=pks, created_by__isnull=True, contact__isnull=True)
        .filter((Q(agent__isnull=False) & _agent_admin_q(user)) | _box_owner_q(user))
        .values_list("pk", flat=True)
    )
    out = set()
    for s in rows:
        if s.pk not in readable:
            continue
        if (s.created_by_id == user.pk or in_it.get(s.pk) in _WRITE_ROLES
                or (s.pk in derived and (s.pk in in_it or not sensitivity.is_sensitive(s)))):
            out.add(s.pk)
    return out


#: What a write into a session whose words were deleted is told.
CONTENT_DELETED_REFUSAL = ("This session's content was permanently deleted, so it takes nothing "
                           "more. Start a new session to carry on.")


def is_content_deleted(session) -> bool:
    return session is not None and session.content_deleted_at is not None


def owns_words(user, session) -> bool:
    """Is this session's content `user`'s to delete? THE rule: the person whose session
    it is, and nobody else. The chat they started, or a session discovered on a box they
    own that is not an agent's own work (`is_box_owner`, so a laptop session that has
    fallen off its box's report is still theirs). Never a contact's conversation, and no
    role, runner admin or workspace owner has an override. Whether the REQUEST is that
    person acting as themselves is `harness.acting_person`, asked at the route."""
    if not getattr(user, "is_authenticated", False) or session is None or session.contact_id is not None:
        return False
    if session.created_by_id is not None:
        return session.created_by_id == user.pk
    return session.agent_id is None and is_box_owner(user, session)


def others_in_it(user, session) -> bool:
    """Is this someone else's conversation too? Anyone else added to it, a channel
    thread it lives in, or anyone else who ever spoke in it: a line someone else wrote,
    or a turn someone else asked for, including people since taken out of it."""
    if SessionParticipant.objects.filter(session=session).exclude(user=user).exists():
        return True
    if any(channel_bindings.of(session).values()):
        return True
    authors = (session.messages.filter(author__isnull=False)
               .values_list("author", flat=True).distinct())
    if any(isinstance(a, dict) and (a.get("contact_id") or a.get("user_id") not in (None, user.pk))
           for a in authors):
        return True
    return Turn.objects.filter(sensitivity.turns_of_q(session.pk)).filter(
        Q(initiator_contact__isnull=False)
        | (Q(initiator_user__isnull=False) & ~Q(initiator_user=user))).exists()


#: What a caller who may read a session but not pull from its runner is told.
PULL_REFUSED = ("Only the person whose machine this session runs on, or someone they "
                "added to it, can ask that machine for more. You can read what it has "
                "already sent.")


def may_pull(user, session) -> bool:
    """May `user` make canopy ask the session's runner for something — stream it
    live (`attach`) or ship its history (`backfill`)?

    Canopy only ever operates on what a machine already SENT; it reaches down to
    a box only when its owner, or someone they explicitly let in, asks. So: the
    owner of the box a discovered session runs on (even of a sensitive one, whose
    words still go only to its own people), and anyone the rule lets write in it
    — its creator, an agent's admins for the agent's own thread, a participant
    added as owner or editor. A coach reading under a review grant, a runner
    admin, a viewer, and any agent login not explicitly added read the stored
    rows and nothing more."""
    if not getattr(user, "is_authenticated", False) or not can_read(user, session):
        return False
    if is_content_deleted(session):
        return False
    return is_box_owner(user, session) or can_write(user, session)


def may_move(user, session) -> bool:
    """May `user` move this session to another runner (`transfer`, `transfer-all`)?
    Anyone who may write in it, or an admin of the box it is on — the person
    trusted with emptying that box. Where it may land is the transfer's own rule
    (`transfer_requests.request`)."""
    if not can_read(user, session) or is_content_deleted(session):
        return False
    if can_write(user, session):
        return True
    binding = _binding(session)
    if binding is None or binding.runner_id is None:
        return False
    return runners.can_administer_runner(user, binding.runner)


def movable_ids(user, sessions) -> set:
    """`may_move` for many sessions at once: the pks of `sessions` `user` may move.

    The same two legs, read once for the page: whoever may write in it
    (`writable_ids`, which already requires reading it and skips a deleted one),
    else an admin of the box it is bound to who may read it. A list shows Transfer
    by this, so it must not disagree with the server's own rule
    (`tests/test_session_transferable.py` holds the two to the same answer)."""
    rows = list(sessions)
    marked = [getattr(s, "_writable_by", None) for s in rows]
    if rows and all(m is not None and m[0] == user.pk for m in marked):
        out = {s.pk for s, m in zip(rows, marked) if m[1]}  # the page's `mark_writable`, same rule
    else:
        out = writable_ids(user, rows)
    bound = {}
    for s in rows:
        if s.pk in out or is_content_deleted(s):
            continue
        b = _binding(s)
        if b is not None and b.runner_id is not None:
            bound[s.pk] = (s, b.runner)
    if bound:
        readable = _readable_among(user, [s for s, _ in bound.values()])
        bound = {pk: r for pk, (_, r) in bound.items()}
        admin = runners.administered_runner_ids(user, [r for pk, r in bound.items() if pk in readable])
        out |= {pk for pk, r in bound.items() if pk in readable and r.pk in admin}
    return out


def own_turn_session(user, turn_id):
    """The ONE conversation an agent's own login may act on without reading it:
    the session of a live turn it is running. None otherwise.

    An agent's own login (`Agent.user`) is not a leg of `visible_session_q`: a
    Slack thread a person started belongs to that person, so the agent answering
    it cannot open it, list it, or name it by id (and must not — that would hand
    it every conversation it ever had). But the agent IS having this
    conversation, and moving it to a new Slack thread or detaching it is part of
    having it (an agent told to "post a new clean thread" must not 404 on its
    own session). So: named by `turn_id`, and only while that turn
    is in flight (claimed, running or waiting on a person), only for the login
    of the agent the turn runs AS, and only inside a workspace that login
    belongs to. Grants nothing to read; the callers decide what acting means
    (`share.share_session`, `share.detach_session`, `share.start_new_thread`).
    """
    turn = _own_live_turn(user, turn_id)
    session = turn.chat_session if turn is not None else None
    if session is None or session.workspace_id not in _tenant_slugs(user):
        return None
    return session


def own_handback_session(user, turn_id):
    """The session an agent's own live turn may say how its work ended in (`set_handback`), and nothing else:

    * a chat turn's conversation (`own_turn_session`);
    * an email turn's work session, the one its runner made for it. Never its `chat_session`: that is the thread's
      anchor, which nobody reads, so a mark left there is lost;
    * for any other turn (dispatched, scheduled, board), the session it runs in when its starter set that to close
      when finished (`close_policy`): the agent's `finished` is what lets it close. Any other session is not the
      agent's to mark.

    Same limits as `own_turn_session`, and a session the runner made must be that same agent's."""
    turn = _own_live_turn(user, turn_id)
    if turn is None:
        return None
    mail = turn.origin == turn.ORIGIN_EMAIL
    if turn.chat_session_id and not mail:
        return own_turn_session(user, turn_id)
    session = turn.canopy_session
    if (session is None or not (mail or session.close_when_finished) or session.agent_id != turn.acting_agent.pk
            or session.workspace_id not in _tenant_slugs(user)):
        return None
    return session


def own_unmarked_session(user, turn_id):
    """The session an agent's own live turn runs in when it may NOT mark it (`own_handback_session` says None), so the
    refusal can say why. It lets the agent do nothing there. None for anyone else's turn, another agent's session, or
    when its login is outside the session's workspace or the agent's."""
    turn = _own_live_turn(user, turn_id)
    session = turn.canopy_session if turn is not None else None
    if (session is None or session.agent_id != turn.acting_agent.pk
            or not {session.workspace_id, turn.acting_agent.workspace_id} <= set(_tenant_slugs(user))):
        return None
    return session


def own_turn_awaits_session(user, turn_id) -> bool:
    """`turn_id` is a live turn this agent's login is running, and canopy has not been told
    yet which session it runs in (an email turn's `chat_session` is only its thread's anchor).
    False for anyone else's turn, which says nothing of it."""
    turn = _own_live_turn(user, turn_id)
    return (turn is not None and not turn.canopy_session_id
            and (not turn.chat_session_id or turn.origin == turn.ORIGIN_EMAIL))


def _own_live_turn(user, turn_id):
    """The turn `turn_id` when it is in flight and runs AS the agent whose own login `user` is."""
    import uuid

    from apps.harness.models import Turn

    if not getattr(user, "is_authenticated", False) or not turn_id:
        return None
    try:
        pk = uuid.UUID(str(turn_id))
    except ValueError:
        return None
    turn = (Turn.objects.select_related("chat_session", "chat_session__agent", "canopy_session", "agent")
            .filter(pk=pk, status__in=list(Turn.NON_TERMINAL - {Turn.QUEUED}))
            .first())
    agent = turn.acting_agent if turn is not None else None
    if agent is None or agent.user_id is None or agent.user_id != user.pk:
        return None
    return turn
