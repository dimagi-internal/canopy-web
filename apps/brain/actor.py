"""Who may manage a workspace's learning: ONE rule, asked by every brain management route.

Configuring learning in a workspace (its "Learning reads", its learners, their targets, schedules and budgets, Run now,
a finding's status, a flag, and the brain page's reads) is the workspace's owners' and admins' (`perms.BRAIN_MANAGE`,
inherited from above) or a canopy admin's, and is open to two kinds of caller:

* the PERSON, as themselves (`person.refusal`: their browser session or a PAT they minted by hand, never over MCP);
* an ADMIN AGENT: the agent's own canopy login, inside its own running turn (the per-turn login canopy issued for it,
  or on a laptop the session-scoped login while its session is held, `turn_asker.serving_turn`; never a stored token),
  where the agent's login AND the person the turn answers to
  (`turn_asker.accountable_person`: its verified asker, the person it was started for, or the schedule's creator) may
  each manage that workspace. An agent with no accountable person behind its turn manages nothing.

Never, whatever else holds: a learning run's own turn (a turn in a conversation stamped `brain_run`, or any credential
or header naming one), so a run cannot widen itself; an OAuth client, a site's or MCP host's delegated token, an
act-as token or a caller token (they speak FOR a person, or for a turn's asker); a guest, a contact, or anyone not an
owner or admin there. An agent SENT to fix one finding may mark that one done without managing anything: `fixer`.
A person's own choices (`/api/me/learning/…`), the manager leg and reporting lines are not
management and stay the person's alone (`person.py`). `tests/test_brain_agent_admin.py`."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from apps.agents.models import Agent
from apps.api.errors import TYPE_FORBIDDEN, ProblemError
from apps.api.never_act_as import refuses_act_as
from apps.canopy_sessions import access
from apps.events import audit
from apps.events import services as events
from apps.harness import turn_agent_tokens, turn_asker
from apps.harness.models import Turn
from apps.tokens import kinds
from apps.workspaces import permissions as perms

from . import facts, lineage, participants
from . import person as person_mod
from .models import BRAIN_RUN_KEY

#: The turn header a request may name a turn with (`harness.acting_person.TURN_HEADER`).
_TURN_HEADER = "HTTP_X_CANOPY_TURN_ID"


def may_manage(user, ws: str) -> bool:
    """May `user` manage learning at `ws`: a canopy admin, or an owner or admin there (inherited from above)."""
    if not ws or not getattr(user, "is_authenticated", False):
        return False
    return bool(getattr(user, "is_superuser", False)) or perms.can(user, ws, perms.BRAIN_MANAGE)


@dataclass(frozen=True)
class Actor:
    """Who is managing: `user` acts (the person, or the agent's own login) and `person` answers for it (the person
    themselves, or the turn's accountable person). `agent` and `turn` are set for an admin agent."""

    user: Any
    person: Any
    agent: Any = None
    turn: Any = None

    @property
    def is_agent(self) -> bool:
        return self.agent is not None

    def may_manage(self, ws: str) -> bool:
        """Both the one acting and the one answering for it manage learning at `ws`."""
        return may_manage(self.user, ws) and (not self.is_agent or may_manage(self.person, ws))

    def managed(self, slugs) -> set[str]:
        """Of `slugs`, where this actor manages learning (`may_manage`, read once per side: `perms.slugs_with`)."""
        slugs = set(slugs)
        out = _managed(self.user, slugs)
        return out & _managed(self.person, slugs) if self.is_agent else out

    @property
    def initiative(self) -> str:
        """How this actor's change was started (`facts.initiative_of`): `person`, or for an agent `asked` or
        `unprompted` by whether a person asked for its turn."""
        return facts.initiative_of(agent=self.is_agent, turn=self.turn)

    @property
    def label(self) -> str:
        """How a record names who did it: "<email>", or "<agent> for <person's email>"."""
        if not self.is_agent:
            return self.user.email
        return f"{self.agent.slug} for {self.person.email}"

    def record(self) -> dict:
        """Who did it, for an audit row or an event: ids and addresses, never a word."""
        if not self.is_agent:
            return {"by_id": self.user.pk, "by": self.user.email}
        return {"by_id": self.user.pk, "by": self.user.email, "agent": self.agent.slug, "turn": str(self.turn.pk),
                "for_id": self.person.pk, "for": self.person.email}


def _managed(user, slugs: set[str]) -> set[str]:
    if getattr(user, "is_superuser", False):
        return set(slugs)
    return set(perms.slugs_with(user, perms.BRAIN_MANAGE, within=slugs))


def _names_a_run(turn) -> bool:
    """`turn` is a learning run's own turn: its conversation is a run's, or canopy started it as one."""
    if turn is None:
        return False
    if (turn.initiator_via or "") == "brain-run":
        return True
    conversation = access.turn_conversation(turn)
    return conversation is not None and BRAIN_RUN_KEY in (conversation.metadata or {})


def _named_turns(request) -> list:
    """Every turn the request names: by its credential (a caller token's turn, a turn's own login) or a header."""
    out = []
    try:
        out.append(lineage.turn_of_request(request))
    except Exception:  # noqa: BLE001 — a credential that names no turn names none
        pass
    named = (getattr(request, "META", None) or {}).get(_TURN_HEADER) or ""
    if named:
        try:
            out.append(Turn.objects.select_related("chat_session").filter(pk=named).first())
        except Exception:  # noqa: BLE001 — not a turn id: names no turn
            pass
    cred = getattr(request, "auth_credential", None) or {}
    if cred.get("turn_id"):
        out.append(Turn.objects.select_related("chat_session").filter(pk=cred["turn_id"]).first())
    return [t for t in out if t is not None]


def resolve(request) -> tuple[Actor | None, str]:
    """The actor behind `request`, or (None, why not). Never names a person in its reason."""
    if any(_names_a_run(t) for t in _named_turns(request)):
        return None, "brain_run"
    if person_mod.refusal(request) is None:
        return Actor(user=request.user, person=request.user), ""
    agent, turn, why = _turn_of(request)
    if turn is None:
        return None, why
    accountable = turn_asker.accountable_person(turn)
    if accountable is None:
        return None, "no_accountable_person"
    return Actor(user=request.user, person=accountable, agent=agent, turn=turn), ""


def for_turn(turn) -> tuple[Actor | None, str]:
    """What `resolve` answers the agent `turn` runs, on its own login inside that turn: for what canopy hands it at the
    claim, when it has made no request yet."""
    if _names_a_run(turn):
        return None, "brain_run"
    if turn_agent_tokens.refusal(turn):      # it gets no login of its own: a person's direct turn, a confined one
        return None, "not_in_its_turn"
    accountable = turn_asker.accountable_person(turn)
    if accountable is None:
        return None, "no_accountable_person"
    agent = turn_agent_tokens.turn_agent(turn)
    return Actor(user=agent.user, person=accountable, agent=agent, turn=turn), ""


def in_its_turn(request) -> tuple[Any, Any, str]:
    """(agent, turn, "") when `request` is an agent's own login inside its own running turn, whoever answers for that
    turn and never a learning run's; else (None, None, why not)."""
    if any(_names_a_run(t) for t in _named_turns(request)):
        return None, None, "brain_run"
    return _turn_of(request)


def agent_of_login(user):
    """The agent whose own login `user` is, or None for a person."""
    return Agent.objects.filter(user=user).first()


def _turn_of(request) -> tuple[Any, Any, str]:
    if getattr(request, "contact", None) is not None or getattr(request, "runner_token", None) is not None:
        return None, None, "not_an_agent"
    user = getattr(request, "user", None)
    if not getattr(user, "is_authenticated", False):
        return None, None, "anonymous"
    # Only the login canopy issued for one running turn (a PAT the server holds as a `TurnAgentToken`): an OAuth
    # client, a delegated or act-as token and a caller token speak for a person or a turn's asker, never the agent.
    if kinds.of_request(request) is not kinds.KINDS[kinds.PAT]:
        return None, None, "credential"
    turn = turn_asker.serving_turn(user, session_login_live=True)
    agent = turn_asker.turn_agent(turn) if turn is not None else None
    if agent is None or not agent.is_own_login(user):
        return None, None, "not_in_its_turn"
    if _names_a_run(turn):
        return None, None, "brain_run"
    return agent, turn, ""


def not_yours_to_send() -> ProblemError:
    return ProblemError(403, "You may not send an agent to fix this", type_=TYPE_FORBIDDEN,
                        detail="a system or project finding is sent by the people who may set its status, as "
                               "themselves, or by an admin agent in its own turn")


def nobody_answers(what: str) -> ProblemError:
    """The refusal for an agent's own turn that no person answers for: what it may not do, and who can start one
    that may. It names no person."""
    return ProblemError(403, f"No person answers for this turn, so it may not {what}", type_=TYPE_FORBIDDEN,
                        detail=f"an agent may {what} only in a turn a person answers for: one a workspace "
                               "owner or admin asked for, or a schedule they set up. A turn the agent started "
                               "itself answers to no one; ask that person to start it")


def reading_refusal(user, acting: Actor | None, why: str, slugs) -> ProblemError | None:
    """Why the agent behind a request can see no finding in `slugs` (`why`: `resolve`'s), or None when it manages
    learning there, or is no agent. It names no person."""
    what = "read learning's findings"
    if why == "brain_run":
        return ProblemError(403, "A learning run does not read findings", type_=TYPE_FORBIDDEN,
                            detail="a learning run's own turn learns from the sessions it is given: what it may know "
                                   "of earlier findings is in its `open_findings` (who_is_asking, `brain_run`)")
    if why == "no_accountable_person":
        return nobody_answers(what)
    if acting is None:
        if not participants.is_agent_login(user):
            return None
        return ProblemError(403, f"This login may not {what}", type_=TYPE_FORBIDDEN,
                            detail=f"an agent may {what} only from inside its running turn, with the login canopy "
                                   "issued for that turn: a stored token, or a turn that has ended, may not. Ask from "
                                   "a turn a workspace owner or admin asked for")
    if acting.managed(slugs):
        return None
    lacking = (f"{acting.agent.slug}'s own login is" if not _managed(acting.user, set(slugs))
               else "the person this turn answers to is")
    return ProblemError(403, f"This turn may not {what}", type_=TYPE_FORBIDDEN,
                        detail=f"an agent may {what} where both its own login and the person its turn answers to are "
                               f"an owner or admin of the workspace; here {lacking} not, and "
                               "nothing here is open to it as a coach or a project's reader. An owner or admin can "
                               "start the turn themselves, or change the role")


@refuses_act_as("only a person may do this, as themselves, or an admin agent in its own turn")
def of(request) -> Actor:
    """The actor behind `request`, else a 403. A learning run's own turn is told so, and so is an agent in its own turn
    that no person answers for (it can only be told what to change, never who); anyone else is told nothing."""
    actor, why = resolve(request)
    if actor is None:
        if why == "brain_run":
            raise ProblemError(403, "A learning run may not manage learning", type_=TYPE_FORBIDDEN,
                               detail="a learning run's own turn cannot change what it reads, its budget, its targets "
                                      "or its findings, or run itself")
        if why == "no_accountable_person":
            raise nobody_answers("manage learning")
        raise ProblemError(403, "Only a person as themselves, or an admin agent in its own turn, may do this",
                           type_=TYPE_FORBIDDEN)
    return actor


def note(request, actor: Actor) -> None:
    """Put who acted on the request's settings audit row (`audit.note_acting`)."""
    audit.note_acting(request, actor.record())


def event(actor: Actor, *, kind: str, summary: str, workspace, payload: dict) -> None:
    """One `brain.manage` event in `workspace` for an act that is not a setting (Run now, a flag), naming who did it."""
    try:
        events.record([{"source": "brain.manage", "kind": kind, "summary": f"{actor.label}: {summary}"[:500],
                        "payload": {**payload, **actor.record()}}], workspace=workspace)
    except Exception:  # noqa: BLE001 — a log line never fails the act
        logging.getLogger(__name__).exception("could not record %s", kind)
