"""Whether a trigger's next turn asks a person first or acts on its own, said before it runs.

The Triggers tab shows it beside each trigger and beside "Follow the agent's own rules" in the form, so
nobody lets strangers' mail be answered unread without seeing it. The answer is asked of the rungs a claim
asks (`turn_mode`), about the turn the trigger would start, never worked out a second way.

It errs towards `auto`: an admission rule that may raise the turn on some machine counts as raising it.
"""
from __future__ import annotations

from apps.admission import evaluate as admission

from . import initiator as who
from . import schedule_hooks, triggers, turn_mode
from .models import AgentSchedule, Turn


class Modes:
    """One agent's answers. The agent's rules are read once, for a whole list."""

    def __init__(self, agent) -> None:
        self.agent = agent
        self._rules = turn_mode.load_rules([agent.pk])
        self._admits_auto = admission.may_raise(agent)
        self._own: dict[tuple, str] = {}

    def own_rules(self, *, kind: str, creator, sender: str = "") -> str:
        """The mode of a trigger that names none of its own: the agent's rules, bounded by its creator."""
        key = (kind, getattr(creator, "pk", None), sender)
        if key not in self._own:
            self._own[key] = self._resolve(kind=kind, creator=creator, sender=sender)
        return self._own[key]

    def of(self, trigger: AgentSchedule) -> dict:
        """What the trigger's row and form show. None for a plain job, which runs no agent, nor for a schedule
        another app fires (a check-in, a learning target): that app decides whose run it is, so not said here."""
        if trigger.job or schedule_hooks.owns(trigger):
            return {"own_rules_mode": "", "next_mode": ""}
        creator = triggers.accountable(trigger)
        own = self.own_rules(kind=trigger.kind, creator=creator, sender=trigger.sender_address)
        if trigger.turn_mode == turn_mode.AUTO:
            admin = creator is not None and self.agent.is_admin(creator)
            return {"own_rules_mode": own, "next_mode": turn_mode.AUTO if admin else turn_mode.MANUAL}
        return {"own_rules_mode": own, "next_mode": trigger.turn_mode or own}

    def _resolve(self, *, kind: str, creator, sender: str) -> str:
        mail = kind == triggers.INBOUND_MAIL
        via = triggers.VIA if kind in triggers.MAIL_KINDS else "schedule"
        turn = Turn(
            agent=self.agent, origin=Turn.ORIGIN_EMAIL if mail else Turn.ORIGIN_CANOPY_SCHEDULER,
            origin_ref={"from": sender} if mail else {"trigger_kind": kind},
            **who.system(via=f"{via}:", accountable=creator).fields())
        mode = turn_mode.for_turn(turn, self._rules, fresh=True)
        if mode.mode == turn_mode.MANUAL and mode.raisable and self._admits_auto(turn):
            return turn_mode.AUTO
        return mode.mode
