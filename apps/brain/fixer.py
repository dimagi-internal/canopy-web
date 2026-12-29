"""An agent sent to fix one finding opens that finding and marks it done, though it manages no learning there.

Sent means canopy recorded it, one of two ways, never that the agent says so:

* a dispatch that named it (`harness.sent_to_fix`), made by someone who may set its status. The link carries the person
  who answers for it, so the turn may be one nobody else answers for; it holds for that turn alone.
* the conversation a person asked for its fix in (`fixes.start`, whose session is FOR the finding: `work_kind`). There
  the person this turn answers to must be one who may set its status.

Either way whoever sent it must still be able to, and the agent must be a member of the finding's workspace and, for a
finding about a project or a group of them, read that learning itself (`_reads_subject`). It may set
`done` on an open or accepted finding, by the route and with the proof (`evidence`, `proof`) of any agent, and nothing
else. A learning run's turn, a confined or sensitive one, a contact's, and every token but the turn's own login are
refused (`actor.in_its_turn`, `sent_to_fix.own_turn`).

What it reads (`shown`) is what a brief carries (`fixes.brief`): the finding's own words. Its evidence quotes other
people's sessions, so a quote is there only when the agent's login may read the session it came from."""
from __future__ import annotations

from dataclasses import dataclass

from apps.agents.models import AgentProject
from apps.agents.services.projects import project_learning_q
from apps.harness import caller_context, sent_to_fix, turn_asker
from apps.harness.models import SentToFix
from apps.workspaces import role_cap
from apps.workspaces import services as wsvc

from . import actor as actor_mod
from . import findings, groups
from .models import CANOPY_WIDE, PROJECT, BrainOutput

#: The fields of a finding's body its fixer reads, beside the evidence it may read.
WORDS = ("type", "signal", "severity", "what_happened", "summary", "suggested_fix", "first_step", "success_measure",
         "not_checked", "fix_belongs", "outcome_signal", findings.WORTH_KNOWING)
#: The parts of its judgment the brief carries too.
JUDGED = ("question", "link")


@dataclass(frozen=True)
class Sent:
    """The finding, and who marks it: the agent, and the person who answers for its being sent."""

    out: BrainOutput
    actor: actor_mod.Actor

    def record(self) -> dict:
        return {**self.actor.record(), "sent_to_fix": True}


def _fixable(out: BrainOutput) -> bool:
    return out.kind == findings.FINDING and out.capability.purpose_class in (*CANOPY_WIDE, PROJECT)


def _reads_subject(user, out: BrainOutput) -> bool:
    """`user`, an agent's login, reads the learning of what `out` is about: being sent never opens a personal project, or
    one whose learning is its own people's, to an agent that is not on it."""
    if out.capability.purpose_class != PROJECT:
        return True
    if out.subject_type == "group":
        return groups.readable(user).filter(pk=out.subject_group_id).exists()
    return AgentProject.objects.filter(project_learning_q(user), pk=out.subject_project_id).exists()


def may_finish(agent, out: BrainOutput) -> bool:
    """Whether `agent`, sent to fix `out`, could open it and mark it done."""
    return (agent.user is not None and _fixable(out)
            and sent_to_fix.may_reach(agent, agent.user, out.workspace_id) and _reads_subject(agent.user, out))


def sender(request, output_id: int) -> sent_to_fix.Sender:
    """Who sends an agent to fix it: someone who may set its status themselves (`actor.of`, a 403 otherwise)."""
    from .api_admin import settable_or_refuse  # noqa: PLC0415 — cycle: api_admin reads this module

    actor = actor_mod.of(request)
    out = settable_or_refuse(actor, output_id, wsvc.user_workspace_slugs(actor.user))
    allowed, _turn = sent_to_fix.sender_turn(request)
    if not allowed or not _fixable(out):
        raise actor_mod.not_yours_to_send()
    return sent_to_fix.Sender(user=actor.user, person=actor.person, workspace=out.workspace_id,
                              could_open=lambda agent: may_finish(agent, out))


def sent(request, output_id: int) -> Sent | None:
    """The finding `output_id` when `request` is made by the agent sent to fix it, inside that turn; else None. None too
    for an agent that may set its status anyway, which being sent never narrows."""
    agent, turn, _why = actor_mod.in_its_turn(request)
    if turn is None or sent_to_fix.own_turn(request.user) is None:
        return None
    out = (BrainOutput.objects.select_related("capability", "status_by", "run__session__agent", "workspace")
           .filter(pk=output_id, state=BrainOutput.ACTIVE, workspace_id__in=wsvc.request_member_slugs(request)).first())
    if out is None or not may_finish(agent, out):
        return None
    actor, _why = actor_mod.resolve(request)
    if actor is not None and findings.actor_may_set(actor, out):
        return None
    person = _dispatched_by(request, out) or _asked_by(turn, agent, out)
    if person is None:
        return None
    return Sent(out, actor_mod.Actor(user=request.user, person=person, agent=agent, turn=turn))


def _dispatched_by(request, out: BrainOutput):
    """The person who answers for the dispatch that sent this turn, while its sender may still set the status."""
    row = sent_to_fix.assigned(request, SentToFix.FINDING, out.pk, out.workspace_id)
    if row is None or not turn_asker.is_person(row.answers_for):
        return None
    sending = actor_mod.Actor(user=row.sent_by, person=row.answers_for,
                              agent=actor_mod.agent_of_login(row.sent_by))
    return row.answers_for if findings.actor_may_set(sending, out) else None


def _asked_by(turn, agent, out: BrainOutput):
    """The person this turn answers to, in a conversation that is to fix `out`, while they may set its status in the role
    they started the turn as (`acts_as`)."""
    session = turn.chat_session    # never the one `origin_ref` names, which whoever posted the turn chose
    if session is None or session.agent_id != agent.pk or (session.work_kind, session.work_ref) != (
            findings.FIX_WORK, str(out.pk)):
        return None
    person = role_cap.apply(turn_asker.accountable_person(turn), caller_context.acting_cap(turn))
    return person if person is not None and findings.may_set(person, out) else None


def shown(row: dict) -> dict:
    """`row` (`api_admin.outputs_out`) as the agent sent to fix it sees it."""
    body = row["body"] if isinstance(row["body"], dict) else {}
    mine = {s["source"] for s in row["source_sessions"]}      # the sessions its login may read
    evidence = [e for e in body.get("evidence") or [] if isinstance(e, dict)]
    kept = [e for e in evidence if e.get("source") in mine]
    return {**row, "sent_to_fix": True, "status_by": "", "record": None,
            "body": {**{k: body[k] for k in WORDS if k in body}, "evidence": kept,
                     "evidence_withheld": len(evidence) - len(kept)},
            "judgment": {k: v for k, v in (row["judgment"] or {}).items() if k in JUDGED}}
