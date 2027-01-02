"""An agent acting ON BEHALF OF the person who asked — worked out by canopy-web, never declared.

An agent's turn does the work of the person who started it. When that agent calls canopy
with the login canopy-web issued for the turn (`TurnAgentToken`), the request carries that
person: canopy-web works out who they are from the login alone, on every request, and
judges the decisions below on their access. Whatever turn the agent starts from there
(a dispatch, a send into another session, a new session) is stamped with them
(`origin_ref["on_behalf_of"]`, `services.enqueue_turn`), and the next agent's envelope
names them (`initiator.describe`). Nothing depends on an agent remembering to say it:
otherwise the next agent would be told only "ada, admin" for work a person asked for.

The person is found only when ALL of these hold (`_check`); otherwise the request is the
agent acting for itself, exactly as before:
* the request authenticated with a login canopy-web issued for one turn — never a stored
  PAT, which anything holding it could use to name any turn;
* the turn that login serves NOW — its own turn, or for a session login the session's
  newest turn (each message is its own turn) — is still executing, is not a confined
  turn (read mode or a host site), and runs for this agent;
* that turn was started by a verified, active human (not canopy, not an agent), or was
  itself started on such a person's behalf (the chain carries them), and the request did
  not put itself in a lower role (`acts_as` only lowers).
The person's own turn cap (their `acts_as`) applies to them here as on their turn.

`X-Canopy-On-Behalf-Of: <email>` is still accepted, as an assertion: it must name that
same person, or the request is refused (403, saying why). It adds nothing a request
without it does not get.

What it decides: where the person's work runs (`access.may_pin_runner` — every route that
picks a runner) and whether a dispatch may run `auto` (`turn_gates`). Reads are unchanged:
a turn already reads as its asker wherever that matters (scoped caller tokens). Every
decision made on someone's behalf is recorded: an event, and the turn's
`origin_ref["on_behalf_of"]`.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.agents.models import Agent
from apps.events import services as events
from apps.workspaces import role_cap
from apps.tokens import kinds

from . import initiator as who
from .caller_context import acting_cap, is_verified
from .models import MachineAgentToken, Turn, TurnAgentToken
from .routing import EXECUTING
from .turn_agent_tokens import turn_agent

logger = logging.getLogger(__name__)

#: The request header an agent names the person it acts for with (their email).
HEADER = "HTTP_X_CANOPY_ON_BEHALF_OF"
#: On the request's user: the `OnBehalf` the request declared and canopy-web accepted.
ATTR = "_canopy_on_behalf_of"


class Refused(Exception):
    """The request said it acts for someone, and it may not; the message says why. `code` names the one condition
    that failed, for a caller that says what to do about it (`dispatch_approval`)."""

    def __init__(self, message: str, *, code: str = ""):
        super().__init__(message)
        self.code = code


#: `Refused.code`: the login is not a turn's, was put in a lower role, or serves a turn that is over, confined,
#: another agent's, started by no person, or started by one canopy cannot vouch for.
NOT_A_TURN_LOGIN, LOWER_ROLE, TURN_OVER, CONFINED, OTHER_AGENT, NO_PERSON, NOT_VERIFIED = (
    "not_a_turn_login", "lower_role", "turn_over", "confined", "other_agent", "no_person", "not_verified")


@dataclass
class OnBehalf:
    """The person an agent's request acts for, and the turn that lets it."""

    user: object
    turn: Turn
    agent: Agent
    #: What their access decided on this request, for the record (`note`).
    decided: list[str] = field(default_factory=list)
    #: The turn login (`TurnAgentToken`) the request came with — session-scoped on a laptop.
    login: TurnAgentToken | None = None

    def record(self) -> dict:
        return {"user_id": self.user.pk, "email": self.user.email, "turn": str(self.turn.pk),
                "agent": self.agent.slug, "decided": list(self.decided)}


def of(user) -> OnBehalf | None:
    """The person `user`'s request declared it acts for (and canopy-web accepted), or None
    when it acts for itself."""
    return getattr(user, ATTR, None) if user is not None else None


def asked_by(user) -> OnBehalf | None:
    """`of`, for a service function REST and an MCP tool both call: the MCP path notes the
    login (`remember`) without attaching its person, so work them out from it here, checked
    exactly as `attach` checks them."""
    ob = of(user)
    cred = getattr(user, CREDENTIAL_ATTR, None) if user is not None else None
    if ob is not None or not cred:
        return ob
    try:
        return _check(user, cred, None, session_login_live=True)
    except Refused:
        return None


def subject(user):
    """Whose access a decision is judged on: the person the request acts for, else the
    caller itself."""
    ob = of(user)
    return ob.user if ob is not None else user


def declare(user, credential: dict | None, email: str) -> OnBehalf:
    """Check the request's `X-Canopy-On-Behalf-Of` against the person its login works for,
    and attach them to `user`. Raises Refused."""
    email = (email or "").strip().lower()
    if not email:
        raise Refused("X-Canopy-On-Behalf-Of names no one")
    ob = _check(user, credential, email, session_login_live=True)
    setattr(user, ATTR, ob)
    return ob


def attach(user, credential: dict | None) -> OnBehalf | None:
    """Work out the person `user`'s turn login works for and attach them; None (and nothing
    attached) when it works for no one — a stored token, canopy's own turn, an agent's. A
    session-scoped login counts while its session is held, as in `check`, so work an agent
    starts between the person's messages still carries them."""
    kind = kinds.kind_of(credential or {})
    if kind is None or not kind.may_act_on_behalf:
        return None  # not a turn's login: no lookup at all
    try:
        ob = _check(user, credential, None, session_login_live=True)
    except Refused:
        return None
    setattr(user, ATTR, ob)
    return ob


def check(user, credential: dict | None, *, session_login_live: bool = False) -> OnBehalf:
    """The person `user`'s turn login works for, checked as `attach` checks it, or Refused
    saying why there is none (`harness.act_as` asks it before an agent may ask to act as
    them). `session_login_live`: a SESSION-scoped login (a laptop, where the turn finishes
    as soon as its session exists) also counts while that session is held — active and
    still bound to the runner the login was issued to (`session_held`) — and its person is
    then the session's newest turn's asker, exactly as for an executing one."""
    return _check(user, credential, None, session_login_live=session_login_live)


def session_held(login: TurnAgentToken) -> bool:
    """A session-scoped login's session is active and still bound to its login's runner —
    what keeps the login itself alive (`turn_agent_tokens.revoke_stale`)."""
    from apps.canopy_sessions.models import RunnerBinding, Session  # noqa: PLC0415 — only a session login pays

    return bool(login.session_id) and RunnerBinding.objects.filter(
        session_id=login.session_id, runner_id=login.runner_id,
        session__status=Session.ACTIVE).exists()


def session_active(session_id) -> bool:
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — only a session check pays

    return Session.objects.filter(pk=session_id, status=Session.ACTIVE).exists()


#: How canopy itself queues news in a conversation of a session it started: that session asked, answered,
#: went idle, failed or reported back (`canopy_sessions.child_signals`, `child_failed`, `lineage_api`).
#: Nobody spoke, so `session_person` looks past them.
CHILD_NEWS_VIAS = ("child_asked", "child_answered", "child_idle", "child_failed", "report_back", "report_back_relay")


def session_person(session_id):
    """The person a session's newest turn works for, or None (`_principal`), looking past canopy's own
    news of the sessions it started (`CHILD_NEWS_VIAS`). Everything else counts: a colleague, an agent, a
    schedule."""
    current = newest_turn(session_id, besides=Q(initiator_kind=who.SYSTEM, initiator_via__in=CHILD_NEWS_VIAS))
    if current is None or current.capability:
        return None
    try:
        return _principal(current)
    except Refused:
        return None


def resolve(user, credential: dict | None, email: str) -> OnBehalf:
    """`declare` without attaching: the person, checked against `email`. Raises Refused."""
    email = (email or "").strip().lower()
    if not email:
        raise Refused("X-Canopy-On-Behalf-Of names no one")
    return _check(user, credential, email, session_login_live=True)


def _serving(user, credential: dict | None, *, session_login_live: bool = False):
    """The turn login behind `user`'s request and the turn it serves NOW: `(grant,
    current, agent)`, or Refused saying why the login speaks for no running turn of its
    agent (a stored token, a lower role, a finished turn, a confined one)."""
    cred = credential or {}
    kind = kinds.kind_of(cred)
    if kind is None or not kind.may_act_on_behalf or not cred.get("id"):
        raise Refused("acting on someone's behalf needs the login canopy-web issued for their "
                      "turn; this request used another credential", code=NOT_A_TURN_LOGIN)
    if role_cap.cap_of(user):
        raise Refused("a request in a lower role (acts_as) cannot act on someone's behalf", code=LOWER_ROLE)
    grant = (TurnAgentToken.objects.select_related("turn", "turn__agent", "session")
             .filter(token_id=cred["id"], token__user_id=user.pk).first())
    if grant is None:
        raise Refused("acting on someone's behalf needs the login canopy-web issued for their "
                      "turn; this is a stored token, not a turn's login", code=NOT_A_TURN_LOGIN)
    agent = turn_agent(grant.turn)
    if agent is None or not agent.is_own_login(user):
        raise Refused("this login does not act as the agent its turn runs for", code=OTHER_AGENT)
    current = _current_turn(grant)
    live = current is not None and (
        current.status in EXECUTING or (session_login_live and session_held(grant)))
    if not live:
        raise Refused("the turn this login serves is no longer running, so it acts for no one", code=TURN_OVER)
    if current.capability:
        raise Refused("a confined turn acts for no one but itself", code=CONFINED)
    acting = turn_agent(current)
    if acting is None or acting.pk != agent.pk:
        raise Refused("the turn this login serves now runs for another agent", code=OTHER_AGENT)
    return grant, current, agent


def serving_turn(user, *, credential: dict | None = None,
                 session_login_live: bool = False) -> Turn | None:
    """The one turn `user`'s request is made INSIDE: `user` is an agent's own login and the
    request carries the per-turn login canopy-web issued for a turn of that agent that is
    running now (not a stored token, a finished or confined turn). A session-scoped login
    (a laptop) counts only for a caller that passes `session_login_live`, and then while
    its session is held (`session_held`), serving that session's newest turn. Worked out
    from the server's own record, never from anything the agent sends. `credential`: what the
    request authenticated with (`request.auth_credential`), for a REST caller, where nothing
    was noted on the user (`remember`). None otherwise."""
    cred = (credential or getattr(user, CREDENTIAL_ATTR, None)) if user is not None else None
    if not cred:
        return None
    try:
        return _serving(user, cred, session_login_live=session_login_live)[1]
    except Refused:
        return None


def serving(user, credential: dict | None):
    """`serving_turn` for an explicit credential, plus the session a session-scoped login is held for: `(turn,
    session_id or None)`, or None when the login serves no running turn of its agent."""
    try:
        grant, current, _agent = _serving(user, credential, session_login_live=True)
    except Refused:
        return None
    return current, grant.session_id


def login_facts(user, credential: dict | None) -> dict:
    """Which login an agent's own request came with, from the server's record alone (nothing
    the request says about itself): `{"kind": "turn" | "session", "turn", "runner"}` for one
    canopy-web issued to a machine that had proved itself with its key, `{"kind": "machine",
    "runner"}` for one a machine signed for outside a turn, `{"kind": "stored"}`
    for the agent's long-lived token, which works wherever it is copied. {} when the request
    is not an agent's own token (a person, a browser, a runner's key)."""
    cred = credential or {}
    kind = kinds.kind_of(cred) if user is not None and cred else None
    if kind is None or not kind.may_act_on_behalf or not cred.get("id"):
        return {}
    grant = TurnAgentToken.objects.select_related("runner").filter(
        token_id=cred["id"], token__user_id=user.pk).first()
    if grant is not None:
        return {"kind": "session" if grant.session_id else "turn", "turn": str(grant.turn_id),
                "runner": grant.runner.name}
    machine = MachineAgentToken.objects.select_related("runner").filter(
        token_id=cred["id"], token__user_id=user.pk).first()
    if machine is not None:
        return {"kind": "machine", "runner": machine.runner.name}
    return {"kind": "stored"} if Agent.objects.filter(user_id=user.pk).exists() else {}


def _check(user, credential: dict | None, email: str | None, *,
           session_login_live: bool = False) -> OnBehalf:
    grant, current, agent = _serving(user, credential, session_login_live=session_login_live)
    person = _principal(current)
    if person is None:
        raise Refused("the turn this login serves was not started by a person", code=NO_PERSON)
    if email is not None and person.email.lower() != email:
        raise Refused(f"the turn this login serves was started by {person.email}, not {email}")
    acting_cap(current)  # their own turn's acts_as applies to them here too
    return OnBehalf(user=person, turn=current, agent=agent, login=grant)


def _principal(turn: Turn):
    """The person whose access `turn` may use (`_person_of`), or None. A turn scoped to one person (`READS_FOR`) uses
    nobody's, whoever it was carried on or moved by."""
    return None if reads_for_of(turn) is not None else _person_of(turn)


def _person_of(turn: Turn):
    """The person `turn` does the work of: its verified, active human asker; or, for a turn
    an agent started, the person that agent was already acting for (stamped by the server
    when it started it, so a chain of dispatches keeps them). None for anyone else."""
    if turn.initiator_kind == who.USER and turn.initiator_user_id:
        person = turn.initiator_user
        if _is_person(person):
            if not is_verified(turn):
                raise Refused(f"the turn's asker {person.email} is not verified", code=NOT_VERIFIED)
            return person
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    carried = ref.get("on_behalf_of")
    if isinstance(carried, dict) and carried.get("user_id"):
        person = get_user_model().objects.filter(pk=carried["user_id"]).first()
        if person is not None and _is_person(person):
            return person
    return None


def asking_person(turn: Turn):
    """The person who asked for `turn`'s work (`_principal`): its verified human asker, or the person a dispatch
    carried. None when no person asked: a schedule firing, a learning run, an agent's own work (whoever set a schedule
    up answers for it, `accountable_person`, but did not ask for this run of it), or an asker canopy cannot vouch
    for."""
    try:
        return _principal(turn)
    except Refused:
        return None


def accountable_person(turn: Turn):
    """The person `turn` answers to: the person it does the work of (`_principal`), else, for a turn canopy started
    (a schedule firing), the person who set it up (a system turn's `initiator_user`). None when no active person
    stands behind it (an agent's own work, an unverified asker, a contact)."""
    try:
        person = _principal(turn)
    except Refused:
        return None
    if person is not None:
        return person
    if (turn.initiator_kind == who.SYSTEM and turn.initiator_user_id and reads_for_of(turn) is None
            and _is_person(turn.initiator_user)):
        return turn.initiator_user
    return None


def _is_person(user) -> bool:
    return bool(user is not None and user.is_active
                and not Agent.objects.filter(user_id=user.pk).exists())


def is_person(user) -> bool:
    """`user` is an active person, never an agent's own login: whether anyone answers for what is recorded as theirs."""
    return _is_person(user)


def turn_id_of(credential: dict | None) -> str:
    """The turn a request was made in, for a record of it: the one its credential was issued for
    (a caller token, an act-as-you permission, a turn's login; for a session's login, that
    session's newest turn). "" for any other credential. From the server's own record alone,
    never from a header, and never a permission: it says nothing about the turn still running."""
    cred = credential or {}
    if cred.get("turn_id"):
        return str(cred["turn_id"])
    kind = kinds.kind_of(cred)
    if kind is None or not kind.may_act_on_behalf or not cred.get("id"):
        return ""
    grant = TurnAgentToken.objects.select_related("turn").filter(token_id=cred["id"]).first()
    if grant is None:
        return ""
    current = _current_turn(grant)
    return str(current.pk if current is not None else grant.turn_id)


def _current_turn(grant: TurnAgentToken) -> Turn | None:
    """The turn the login serves NOW: its own, or for a session login the session's newest
    turn — the person's latest message."""
    if grant.session_id is None:
        return grant.turn
    return newest_turn(grant.session_id)


def named_conversation(turn: Turn):
    """The id of the conversation `turn` says it belongs to: the one it is filed on, else the one its `origin_ref`
    names, when the person it does the work of may write there. That key can come from whoever posted the turn, so
    naming somebody else's conversation makes it no part of it."""
    if turn.chat_session_id:
        return turn.chat_session_id
    from apps.canopy_sessions import access  # noqa: PLC0415 — sessions import the harness
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — as above

    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    try:
        named = uuid.UUID(str(ref.get("chat_session_id") or ""))
    except ValueError:
        return None
    person = accountable_person(turn) or turn.initiator_user  # one canopy cannot vouch for still ends another's
    session = Session.objects.select_related("agent").filter(pk=named).first() if person is not None else None
    return named if session is not None and access.can_write(person, session) else None


def newest_turn(session_id, *, besides: Q | None = None) -> Turn | None:
    """The newest turn that drove session `session_id`: one filed on it (its `chat_session`, or the chat its
    `origin_ref` names: `named_conversation`), or one its runner drove it with. A mail turn is filed on its mail-thread conversation while
    the session its runner opened for it is another row, tied to the turn only by the runner and session key its
    binding holds (`turn_agent_tokens.live_session` finds it the same way). `besides`: turns to look past."""
    from apps.canopy_sessions.models import RunnerBinding  # noqa: PLC0415 — only a session check pays

    ours = Q(chat_session_id=session_id)
    bound = (RunnerBinding.objects.filter(session_id=session_id, runner__isnull=False).exclude(session_key="")
             .values_list("runner_id", "session_key", "session__agent_id").first())
    if bound is not None:
        runner_id, key, agent_id = bound
        if agent_id is not None:
            ours |= (Q(claimed_by_id=runner_id, session_key=key)
                     & (Q(agent_id=agent_id) | Q(chat_session__agent_id=agent_id)))
    turns = Turn.objects.select_related("agent", "chat_session__agent", "initiator_user").order_by("-created_at")
    if besides is not None:
        turns = turns.exclude(besides)
    newest = turns.filter(ours).first()
    # Said only by the turn itself, so each is checked, newest first, and only one later than `newest` matters.
    named = turns.filter(origin_ref__chat_session_id=str(session_id), chat_session__isnull=True)
    if newest is not None:
        named = named.filter(created_at__gt=newest.created_at)
    return next((t for t in named.iterator() if str(named_conversation(t)) == str(session_id)), newest)


def note(ob: OnBehalf, decision: str) -> None:
    """Record that `decision` was made on `ob.user`'s access. Never raises."""
    if decision not in ob.decided:
        ob.decided.append(decision)
    try:
        events.record([{
            "source": "harness.turn_asker",
            "kind": "agent.on_behalf.decided",
            "level": "info",
            "key": f"{ob.agent.slug}:{ob.turn.pk}:{decision}",
            "summary": f"{ob.agent.slug}, acting for {ob.user.email} in their turn: {decision}",
            "payload": {"agent": ob.agent.slug, "turn": str(ob.turn.pk), "on_behalf_of": ob.user.email,
                        "decision": decision},
        }], workspace=ob.agent.workspace)
    except Exception:  # noqa: BLE001 — the record must not undo the decision
        logger.exception("on behalf: could not record a decision made for turn %s", ob.turn.pk)


# --- who a turn's login is answering to, for the reads that ask (`AnsweringTo`) -----------
#: On the request's user: the credential the request authenticated with, stashed by the
#: middleware (`remember`) so `standing` can be worked out lazily, only by a read that asks.
CREDENTIAL_ATTR = "_canopy_turn_credential"
STANDING_ATTR = "_canopy_turn_standing"
#: On a turn's `origin_ref`: set by the server when an agent turn nobody asked for starts it.
UNATTENDED_DISPATCH = "unattended_dispatch"
#: On a turn's `origin_ref`: {"user_id": n}, set by the server alone. A turn nobody asked for was
#: dispatched for ONE person who let its agent review them (one person per turn): it reads that
#: person's sessions only, sends mail only to them and gets no GitHub identity, and anything it
#: starts carries the same scope.
READS_FOR = "reads_for"
#: On a turn's `origin_ref`, set by the server alone: {"user_id": n, "agent_id": n}. An agent's login started it from inside
#: work of that agent's that answers to this person (`account_stamp`). Read only to decide when a message is delivered
#: (`rider_standing`); the turn gets no standing from it.
ON_ACCOUNT_OF = "on_account_of"
#: The scope of a turn whose `READS_FOR` names nobody canopy can read: no user has this id.
NOBODY = 0


@dataclass(frozen=True)
class AnsweringTo:
    """Who the running turn behind an agent's login is answering to: one `person_id`
    (its verified human asker, or the person it was started on behalf of), or `unattended`
    (canopy or another agent started it and no person is behind it: a schedule, a trigger,
    a dispatch with no person stamped). `operator`: that person administers the agent
    itself (`Agent.is_admin`), who runs it for everyone it serves. `reads_for`: the one grantor
    a turn nobody asked for was dispatched for (`READS_FOR`); with it, `person_id` is only who moved or repeated that turn. `conversation_id`: its chat, if any."""

    turn_id: str
    person_id: int | None = None
    unattended: bool = False
    operator: bool = False
    reads_for: int | None = None
    conversation_id: str = ""


def remember(user, credential: dict | None) -> None:
    """The route's one call: note which credential `user`'s request carried."""
    if user is not None and credential:
        setattr(user, CREDENTIAL_ATTR, dict(credential))


def standing(user) -> AnsweringTo | None:
    """Whom `user`'s request answers to, from server state alone (`Turn.initiator_*`, the
    server-stamped `origin_ref["on_behalf_of"]`) — nothing the agent sends. None when the
    request is not made inside a running turn of the agent whose login it is (a stored
    token, a session, OAuth, a socket, a finished or confined turn), when its asker is a
    contact or an unverified user, or when the turn is unknown: no standing, so it reads
    nothing that needs one. Judged on the turn's session at read time, so it follows the
    session's newest turn."""
    if user is None:
        return None
    cached = getattr(user, STANDING_ATTR, False)
    if cached is not False:
        return cached
    found = None
    cred = getattr(user, CREDENTIAL_ATTR, None)
    if cred:
        try:
            _, current, agent = _serving(user, cred, session_login_live=True)
            found = _standing_of(current, agent)
        except Refused:
            found = None
    setattr(user, STANDING_ATTR, found)
    return found


def standing_of(turn: Turn, agent: Agent) -> AnsweringTo | None:
    """Whom `turn` of `agent` answers to, asked of the turn itself rather than of a request inside it."""
    return _standing_of(turn, agent)


def _scope_it_reads(turn: Turn, agent: Agent, scope: int) -> tuple[int, int | None, bool]:
    """(what it reads, the person who moved or repeated it, if one did, whether they run the agent). The first is `scope`, or `NOBODY` when a person stands behind `turn` who may not have it: a scoped turn can be moved or
    repeated by somebody, and gives them no one else's sessions unless they run the agent."""
    try:
        person = _person_of(turn)
    except Refused:
        return NOBODY, turn.initiator_user_id, False  # canopy cannot vouch for them
    if person is None and not (turn.initiator_kind in (who.SYSTEM, who.AGENT)
                               or turn.initiator_kind == who.USER and _agent_login(turn.initiator_user)):
        return NOBODY, None, False  # a contact, or nobody established
    if person is None and turn.initiator_kind == who.SYSTEM and turn.initiator_user_id:
        person = None if _agent_login(turn.initiator_user) else turn.initiator_user
    if person is None:
        return scope, None, False
    acting_cap(turn)  # lowers `person` for `is_admin`, as on their own turn
    runs_it = person.is_active and agent.is_admin(person)
    return scope if runs_it or person.is_active and person.pk == scope else NOBODY, person.pk, runs_it


def _standing_of(turn: Turn, agent: Agent) -> AnsweringTo | None:
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    conversation_id = str(turn.chat_session_id or ref.get("chat_session_id") or "")
    if (scope := reads_for_of(turn)) is not None:
        # Before anything else: whoever started, moved or repeated it, a scoped turn stays one.
        reads, person_id, runs_it = _scope_it_reads(turn, agent, scope)
        return AnsweringTo(str(turn.pk), person_id=person_id, unattended=True, operator=runs_it,
                           reads_for=reads, conversation_id=conversation_id)
    try:
        person = _principal(turn)
    except Refused:
        return None  # a human asked, and canopy cannot vouch for them
    if person is None and turn.initiator_kind == who.SYSTEM and turn.initiator_user_id:
        # Canopy started it ON A PERSON'S ACCOUNT (a schedule an editor made, an agent task's
        # follow-up): whoever may create one chose its prompt, so it answers to them as if they
        # asked. An agent's login or a deactivated account as the owner proves no person.
        if not _is_person(turn.initiator_user):
            return None
        person = turn.initiator_user
    if person is not None:
        acting_cap(turn)  # their `acts_as` lowers their administering too, as on their turn
        return AnsweringTo(str(turn.pk), person_id=person.pk, operator=agent.is_admin(person))
    nobody = AnsweringTo(str(turn.pk), unattended=True, conversation_id=conversation_id)
    if turn.initiator_kind in (who.SYSTEM, who.AGENT):
        return nobody
    if (turn.initiator_kind == who.USER and _agent_login(turn.initiator_user)
            and ref.get(UNATTENDED_DISPATCH) is True):
        # Another agent's dispatch, from a turn nobody asked for (`dispatch_stamp`).
        return nobody
    return None  # a contact, an unvouched chain, or nobody established


def reads_for_of(turn) -> int | None:
    """The one grantor `turn` is scoped to (`READS_FOR`), or None when it has no scope. A scope that
    cannot be read is `NOBODY`, never none: the turn then reads and mails nobody."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if READS_FOR not in ref:
        return None
    stamp = ref[READS_FOR]
    who_id = stamp.get("user_id") if isinstance(stamp, dict) else None
    return who_id if type(who_id) is int else NOBODY


def carried_scope(ref: dict, *scopes: int | None) -> dict:
    """What `enqueue_turn` adds to `ref`, which may hold a `dispatch_stamp`, for a turn that goes on with a scoped one:
    the same scope. Two that differ leave `NOBODY`. {} when none of `scopes` is one."""
    if all(s is None for s in scopes):
        return {}
    had = ref[READS_FOR]["user_id"] if READS_FOR in ref else None
    found = {s for s in (had, *scopes) if s is not None}
    return {UNATTENDED_DISPATCH: True, READS_FOR: {"user_id": found.pop() if len(found) == 1 else NOBODY}}


def dispatch_stamp(user, *, reads_for: int | None = None) -> dict:
    """What `enqueue_turn` adds to the origin_ref of a turn started by `user`, an agent's
    login, when no person is behind it: `unattended_dispatch`, only if `user`'s own request
    runs inside a turn nobody asked for, and the one grantor it is for. A scoped turn's scope
    passes down whatever is asked, so it can never start a wider one. A dispatch from anything
    else (a contact's or an unverified user's turn, a stored token) is NOT nobody-asked: it
    carries no stamp and its standing is None. Server-only: `enqueue_turn` drops a client's copy."""
    stand = standing(user)
    if stand is None or not stand.unattended:
        return {}
    scope = stand.reads_for if stand.reads_for is not None else reads_for
    return {UNATTENDED_DISPATCH: True, **({READS_FOR: {"user_id": scope}} if scope is not None else {})}


def account_stamp(user) -> dict:
    """What `enqueue_turn` adds to the origin_ref of a turn an agent's login starts from inside a running turn that answers
    to a person (`ON_ACCOUNT_OF`), carried on from message to message. Nothing for work nobody stands behind, for work in a
    lower role (nor further down), or in a turn whose words another agent wrote. Server-only: `enqueue_turn` and a close-out drop a client's copy."""
    turn = serving_turn(user, session_login_live=True)
    if turn is None or acting_cap(turn) or who.written_by(turn) is not None or _unclear(turn.home_session_id):
        return {}
    agent, person = turn_agent(turn), accountable_person(turn)
    if _agent_login(turn.initiator_user):
        # Sent by an agent itself: whose work it is was written on it. Its person is the one it was sent for, if any;
        # with none, only the same agent's word carries on.
        who_for, by = account_of(turn)
        if who_for is None or (person.pk != who_for if person is not None else by != agent.pk):
            return {}
        return {ON_ACCOUNT_OF: {"user_id": who_for, "agent_id": agent.pk}}
    return {ON_ACCOUNT_OF: {"user_id": person.pk, "agent_id": agent.pk}} if person is not None else {}


def _unclear(session_id) -> bool:
    """Whether some turn of this conversation ran in a lower role, or was sent by an agent that could not say whose work it
    was: what canopy wakes there later names the person, and neither of those."""
    return session_id is not None and Turn.objects.filter(
        Q(chat_session_id=session_id) | Q(canopy_session_id=session_id)).filter(
        Q(origin_ref__has_key="acts_as")
        | (Q(initiator_user__agent_identity__isnull=False) & ~Q(origin_ref__has_key=ON_ACCOUNT_OF))).exists()


def account_of(turn: Turn) -> tuple[int | None, int | None]:
    """(the person, the agent) of `turn`'s `ON_ACCOUNT_OF`; (None, None) without one that can be read."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    stamp = ref.get(ON_ACCOUNT_OF)
    ids = (stamp.get("user_id"), stamp.get("agent_id")) if isinstance(stamp, dict) else ()
    return ids if ids and all(type(i) is int for i in ids) else (None, None)


def scoped_recipient(user):
    """The one address this request may send mail to, when it is an agent's login inside a turn
    scoped to one grantor (`READS_FOR`), else None. The address is their canopy account's."""
    stand = standing(user)
    if stand is None or stand.reads_for is None:
        return None
    person = get_user_model().objects.filter(pk=stand.reads_for).first()
    return (person.email or "").strip().lower() if person is not None else ""


def _agent_login(user) -> bool:
    return bool(user is not None and Agent.objects.filter(user_id=user.pk).exists())
