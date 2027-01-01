"""An agent sent to fix one finding opens that finding and marks it done, though it manages no learning there.

Sent means canopy recorded it, one of three ways, never that the agent says so:

* a dispatch that named it (`harness.sent_to_fix`), made by someone who may set its status. The link carries the person
  who answers for it, so the turn may be one nobody else answers for; it holds for that turn, and for a later one canopy
  itself starts in that conversation to go on with the work.
* a schedule that checks its fix (`ScheduleIn.checks`), set up by someone who may set its status: each turn the clock
  starts from it, with the person who answers for the setting up.
* the conversation a person asked for its fix in (`fixes.start`, whose session is FOR the finding: `work_kind`). There
  the person this turn answers to must be one who may set its status.

Either way whoever sent it must still be able to, and the agent must be a member of the finding's workspace and, for a
finding about a project or a group of them, read that learning itself (`_reads_subject`). It may set
`done` on an open or accepted finding, by the route and with the proof (`evidence`, `proof`) of any agent, and nothing
else; a check says how a fix turned out (`Sent.refusal`): `done` with proof, on one already done too, or `open` with
why; once for each check, and never over what a person set since it started (`Sent.take_result`). A learning run's turn, a confined or sensitive one, a contact's, and every token but the turn's own login are
refused (`actor.in_its_turn`, `sent_to_fix.own_turn`).

What it reads (`shown`) is what a brief carries (`fixes.brief`): the finding's own words. Its evidence quotes other
people's sessions, so a quote is there only when the agent's login may read the session it came from."""
from __future__ import annotations

from dataclasses import dataclass

from django.utils import timezone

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
    check: SentToFix | None = None      # the link of a scheduled check

    @property
    def to_check(self) -> bool:
        return self.check is not None

    def record(self) -> dict:
        return {**self.actor.record(), "sent_to_check" if self.to_check else "sent_to_fix": True}

    def refusal(self, status: str) -> str | None:
        """Why it may not set `status` on the finding as it stands, or None."""
        may = (findings.DONE, findings.OPEN) if self.to_check else (findings.DONE,)
        when = (*findings.FOLDS_INTO, findings.DONE) if self.to_check else findings.FOLDS_INTO
        if status in may and self.out.status in when:
            return None
        what = ("you were sent to check its fix: you may set it `done`, with proof, or `open`, with `why`, while it is "
                "open, accepted or done" if self.to_check else
                "you may set it `done`, with its proof, while it is open or accepted")
        return f"{what}; it is {self.out.status}. For anything else, report back to whoever sent you"

    def take_result(self, status: str) -> str | None:
        """Take this check's one result, or say why it may not set `status`. Call it in the transaction that sets it:
        both rows are held until then, so of two calls one is refused, and a refused status leaves the result to give.
        The result, and when the check began, are on its first link: every turn that goes on with it shares that one, and
        canopy wrote it as the first turn was made, where a turn's own times are partly its agent's word."""
        link = SentToFix.objects.select_for_update(of=("self",)).get(pk=self.check.first_id or self.check.pk)
        if link.result_at is not None:
            return ("this check has recorded its result, and a check records one. If it was wrong, report back to "
                    "whoever answers for the check")
        now = BrainOutput.objects.select_for_update().get(pk=self.out.pk)
        if now.person_said_at is not None and now.person_said_at > link.created_at:
            return (f"a person said it is {now.status} after this check started, and their word stands. Report what you "
                    "found to whoever answers for the check")
        self.out.status = now.status
        if (why := self.refusal(status)) is None:
            SentToFix.objects.filter(pk=link.pk).update(result_at=timezone.now())
        return why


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
    link = _link(request, out)
    person = link.answers_for if link is not None else _asked_by(turn, agent, out)
    if person is None:
        return None
    return Sent(out, actor_mod.Actor(user=request.user, person=person, agent=agent, turn=turn),
                check=link if link is not None and link.to_check else None)


def _link(request, out: BrainOutput) -> SentToFix | None:
    """The link that sent this turn to `out`, while its sender may still set the status and a person answers for it."""
    row = sent_to_fix.assigned(request, SentToFix.FINDING, out.pk, out.workspace_id)
    if row is None or not turn_asker.is_person(row.answers_for):
        return None
    sending = actor_mod.Actor(user=row.sent_by, person=row.answers_for,
                              agent=actor_mod.agent_of_login(row.sent_by))
    return row if findings.actor_may_set(sending, out) else None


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
    return {**row, "sent_to_fix": True, "status_by": "", "record": None, "person_said_at": None, "opened": None,
            "body": {**{k: body[k] for k in WORDS if k in body}, "evidence": kept,
                     "evidence_withheld": len(evidence) - len(kept)},
            "judgment": {k: v for k, v in (row["judgment"] or {}).items() if k in JUDGED}}
