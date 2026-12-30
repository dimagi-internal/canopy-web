"""Who an AWS role request, and the grant it becomes, belongs to: the ONE conversation that asked.

A person approves a role for one piece of work, so the grant (`AgentAwsRoleRequest`) answers only the conversation
that asked for it; every other one of the same agent gets the ordinary `approval_required`.

The conversation is worked out here from the request's own credential, on the server, and never from anything the
caller sends (`X-Canopy-Parent-*` headers and `Turn.origin_ref` are claims, so neither is read):

* an agent's turn or session login (`TurnAgentToken`): the laptop session it is held for, else the conversation of
  the turn it serves (`sensitivity.conversation_of`). A cloud turn may ask before its runner has recorded the
  session it opened: then the turn stands for the conversation, and a later turn of that session finds the grant
  through it (`Asker.rows`). A turn with no conversation at all keeps its grant to itself.
* a token that names its turn (a caller token, an act-as-you token): that turn's conversation.
* a person's own token, outside any turn (a member at a CLI): no conversation, so the request is THEIRS. It answers
  that person's own token calls and nobody else's, no turn of the agent included.
* an agent's stored login proves no conversation (`turn_asker._serving`), so it can neither ask nor use a grant. A
  role the agent stands for needs no grant and is unaffected.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.db.models import Q

from .models import Agent, AgentAwsRoleRequest

#: What a caller whose login proves no conversation is told.
NO_CONVERSATION = ("a grant belongs to the conversation that asks for it, and this login does not say which one that "
                   "is (it is the agent's stored login). Ask from a turn or session canopy started, which has its "
                   "own login, or as yourself with your own token")


@dataclass(frozen=True)
class Asker:
    #: `AgentAwsRoleRequest.CONVERSATION`, `PERSON`, or "" for a login that proves neither.
    asked_from: str = ""
    session_id: object = None
    turn: object = None
    user: object = None

    def rows(self) -> Q | None:
        """The requests and grants that are this asker's, or None when it can have none."""
        if self.asked_from == AgentAwsRoleRequest.PERSON:
            return Q(asked_from=self.asked_from, requested_by=self.user)
        if self.asked_from != AgentAwsRoleRequest.CONVERSATION:
            return None
        mine = Q(turn=self.turn)
        if self.session_id is not None:
            mine |= Q(session_id=self.session_id) | Q(session__isnull=True, turn__canopy_session_id=self.session_id)
        return Q(asked_from=self.asked_from) & mine

    def holds(self, row: AgentAwsRoleRequest) -> bool:
        """Is this request or grant this asker's own (`rows`)?"""
        mine = self.rows()
        return mine is not None and AgentAwsRoleRequest.objects.filter(mine, pk=row.pk).exists()

    def fields(self) -> dict:
        """What a request this asker files records about it."""
        return {"asked_from": self.asked_from, "session_id": self.session_id, "turn": self.turn}


def of_request(request) -> Asker:
    from apps.harness import turn_asker  # noqa: PLC0415 — harness imports this app's models
    from apps.harness.models import Turn  # noqa: PLC0415 — as above
    from apps.harness.sensitivity import conversation_of  # noqa: PLC0415 — as above

    user, cred = request.user, getattr(request, "auth_credential", None) or {}
    session_id = turn = None
    if cred.get("turn_id"):
        turn = Turn.objects.filter(pk=cred["turn_id"]).first()
    else:
        served = turn_asker.serving(user, cred)
        if served is not None:
            turn, session_id = served
        elif not Agent.objects.filter(user_id=user.pk).exists():
            return Asker(AgentAwsRoleRequest.PERSON, user=user)
    if turn is None:
        return Asker()
    if session_id is None:
        session_id = getattr(conversation_of(turn), "pk", None)
    return Asker(AgentAwsRoleRequest.CONVERSATION, session_id=session_id, turn=turn, user=user)


def session_of(row: AgentAwsRoleRequest):
    """The conversation a request belongs to, as known now, or None."""
    return row.session or (row.turn.canopy_session if row.turn is not None else None)
