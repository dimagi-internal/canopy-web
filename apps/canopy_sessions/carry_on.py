"""Carrying on with work that was cut off to move its session (`runner_leave.py`).

An idle session that moves is told to report and wait. One whose run canopy stopped
part way was doing something somebody asked for, so the turn that starts it again says
what happened, has it check what was already done, and carries on.

That turn works for whoever the stopped run worked for (`as_run`): the same asker, the
same access profile, the same trigger and agent task, the same person an agent acted
for. Never the person replacing the machine, who may have far more access than the
contact whose question was being answered. It is not a second occurrence of a schedule,
so it carries the trigger (whose posture it keeps) and never the `schedule_id`.
"""
from __future__ import annotations

from apps.agents import turn_context
from apps.harness import initiator as who
from apps.harness import services as harness_services
from apps.harness import triggers
from apps.harness.models import Turn

from .models import RunnerBinding, Session

#: The most of the stopped run's own prompt the new turn repeats.
MAX_REQUEST = 4000
MAX_QUESTION = 4000

BRIEF = (
    "{source} is being replaced, and your run was stopped part way so this conversation could "
    "{moved}. Nobody asked for the work to stop: carry on with it and finish it.\n\n"
    "First find out what was already done, from the conversation, the files and the outside "
    "systems themselves, before you repeat any step. Take most care with anything that reaches "
    "outside this machine (an email or message sent, a post, a merge, a payment, a record "
    "changed): the last step may have taken effect even though its result never came back. Do "
    "not start the work again from the beginning. If you cannot tell whether an outside step "
    "happened, say so and ask instead of repeating it.")
MOVED = "move to this machine"
STAYED = "move, and then it did not move: you are still on the same machine"

ASK_BRIEF = (
    "{source} is being replaced, and this conversation was interrupted for that while it was "
    "waiting for a person's answer. Nothing else was in progress. Ask the question again now, "
    "with the same choices, and wait for the answer, unless the conversation shows it was already "
    "answered. If it asked for permission to take a step, take the same step again so permission "
    "is asked for again. Do nothing that depends on the answer until you have it.")

NOT_ALLOWED_BRIEF = (
    "Your run was stopped part way so this conversation could move to this machine, and the "
    "person it was working for may no longer have you work for them. Do not carry on with it. "
    "Say briefly how far it got, and wait.")


def question_of(binding: RunnerBinding | None) -> str | None:
    """The question this session is blocked on, as text to ask it again from, or None
    when it waits for nobody: no dialog is up, or someone has answered it and the box
    is about to press the key."""
    if binding is None or not binding.pending_question or binding.pending_answer:
        return None
    menu = binding.pending_question
    asks = [q for q in (menu.get("questions") or []) if isinstance(q, dict)] or [menu]
    lines = [str(menu.get("title") or "").strip(), str(menu.get("body") or "").strip()]
    for ask in asks:
        lines.append(str(ask.get("question") or "").strip())
        for option in ask.get("options") or []:
            if isinstance(option, dict) and option.get("label"):
                about = str(option.get("description") or "").strip()
                lines.append(f"- {option['label']}" + (f": {about}" if about else ""))
    return "\n".join(line for line in lines if line)[:MAX_QUESTION]


def brief(*, source: str, turn: Turn | None, question: str | None, moved: bool = True) -> str:
    """What the turn that carries on is told, after the transfer preamble: ask the open
    `question` again, or carry on with what `turn` was doing."""
    if question is not None:
        return ASK_BRIEF.format(source=source) + (f"\n\nThe question:\n\n{question}" if question else "")
    text = BRIEF.format(source=source, moved=MOVED if moved else STAYED)
    asked = request_of(turn)
    return text + (f"\n\nThe stopped run had been asked:\n\n{asked}" if asked else "")


def request_of(turn: Turn | None) -> str:
    """What the work was asked for: the stopped run's prompt, or, when that run was
    itself carrying on from one stopped earlier, the first one's."""
    seen = set()
    while turn is not None and turn.pk not in seen:
        seen.add(turn.pk)
        ref = turn.origin_ref or {}
        if not ref.get(harness_services.CONTINUES):
            return "" if ref.get("transfer_from") else (turn.prompt or "").strip()[:MAX_REQUEST]
        turn = Turn.objects.filter(pk=ref[harness_services.CONTINUES]).first()
    return ""


def as_run(turn: Turn) -> tuple[dict, dict]:
    """(`origin_ref` keys, `enqueue_turn` arguments) that make a new turn work for
    whoever `turn` worked for."""
    was = turn.origin_ref or {}
    ref = {k: was[k] for k in ("agent_task", "on_behalf_of", "trigger_id", "trigger_name",
                               "trigger_kind") if was.get(k)}
    if was.get("schedule_id") and not ref.get("trigger_id"):
        ref.update(trigger_id=was["schedule_id"], trigger_name=was.get("schedule_name", ""),
                   trigger_kind=triggers.CRON)
    return ref, {
        "continues": turn, "enqueued_by": turn.enqueued_by,
        "capability": turn_context.requested_of(turn),
        "initiator": who.Initiator(
            turn.initiator_kind or who.UNKNOWN, turn.initiator_via or "transfer",
            turn.initiator_assurance, user=turn.initiator_user, contact=turn.initiator_contact,
            agent_slug=turn.initiator_agent),
    }


def where_it_is(session: Session, *, source: str, turn: Turn, question: str | None, key: str) -> Turn:
    """Have a session that was cut off to be moved, and then was not moved, carry on
    where it is. `key` makes a repeat collapse onto the same turn."""
    from .send import default_origin  # noqa: PLC0415 — cycle: send -> placement -> handoff -> this

    ref, asker = as_run(turn)
    binding = getattr(session, "runner_binding", None)
    return harness_services.enqueue_turn(
        session=session, origin=default_origin(session), initiator=asker.pop("initiator"),
        idempotency_key=f"carry-on:{session.pk.hex}:{key}",
        prompt=brief(source=source, turn=turn, question=question, moved=False),
        origin_ref={**ref, "chat_session_id": str(session.pk),
                    "thread_key": (binding.thread_key if binding is not None else "") or str(session.pk)},
        parent={"session": session}, **asker)[0]
