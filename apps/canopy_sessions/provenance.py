"""How a session went, from its turns: who started it, in what mode, and what the person did after.

Counts and modes only, never words: what brain_read hands a learner beside the transcript, so it
can tell an auto-started session that ran to the end on its own from one a person had to step into,
and a person answering the agent's question from one widening the work after it said it was done.

- `first_turn_mode`: the mode the first claimed driving turn ran in ("auto", "manual", "").
- `started_on_its_own`: `feed.turn_ran_on_its_own` on that turn (auto, not a person's chat).
- `first_turn_completed_without_person`: it started on its own and that first turn finished done.
- `person_turns_after`: turns a person asked for themselves after the first (`staleness.person_turn_q`).
- `follow_ups_after_questions`: of those, the ones answering a turn that handed back `asks`.
- `scope_extensions`: of those, the ones that came after a turn handed back `finished`: more work
  asked for once the agent had said it was done.
- `faults`: its turns that were faults the fleet owned (`faults.count_for`) — which agents and
  runners hang.
"""

from __future__ import annotations

from apps.harness.models import Turn

from . import faults, feed, staleness
from .feed import ASKS, FINISHED


def of(session) -> dict:
    turns = list(staleness.driving_turns_of(session).order_by("created_at", "pk"))
    claimed = [t for t in turns if t.turn_mode]
    first = claimed[0] if claimed else (turns[0] if turns else None)
    if first is None:
        return {"first_turn_mode": "", "started_on_its_own": False,
                "first_turn_completed_without_person": False, "person_turns_after": 0,
                "follow_ups_after_questions": 0, "scope_extensions": 0, "faults": 0}
    on_its_own = feed.turn_ran_on_its_own(session, first)
    person = set(staleness.driving_turns_of(session).filter(staleness.person_turn_q())
                 .values_list("pk", flat=True))
    after = turns[turns.index(first) + 1:]
    asks = extends = count = 0
    for prev, turn in zip([first, *after], after):
        if turn.pk not in person:
            continue
        count += 1
        asks += prev.handback == ASKS
        extends += prev.handback == FINISHED
    return {"first_turn_mode": first.turn_mode, "started_on_its_own": on_its_own,
            "first_turn_completed_without_person": on_its_own and first.status == Turn.DONE,
            "person_turns_after": count, "follow_ups_after_questions": asks, "scope_extensions": extends,
            "faults": faults.count_for(session)}
