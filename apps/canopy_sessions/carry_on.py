"""Carrying on with work that was cut off: to move its session (`runner_leave.py`), or by
its process stopping under it with nobody asking (`after_cut_off`, sent by `faults.sweep`).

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

import dataclasses
import re

from apps.agents import turn_context
from apps.common import redact
from apps.harness import initiator as who
from apps.harness import repeat, triggers
from apps.harness import services as harness_services
from apps.harness.models import Runner, Turn

from .models import Message, RunnerBinding, Session

#: The most of the stopped run's own prompt the new turn repeats.
MAX_REQUEST = 4000
MAX_QUESTION = 4000

#: What any run that carries on is told: what was done already comes first.
CHECK_FIRST = (
    "First find out what was already done, from the conversation, the files and the outside "
    "systems themselves, before you repeat any step. Take most care with anything that reaches "
    "outside this machine (an email or message sent, a post, a merge, a payment, a record "
    "changed): the last step may have taken effect even though its result never came back. Do "
    "not start the work again from the beginning. If you cannot tell whether an outside step "
    "happened, say so and ask instead of repeating it.")
BRIEF = (
    "{source} is being replaced, and your run was stopped part way so this conversation could "
    "{moved}. Nobody asked for the work to stop: carry on with it and finish it.\n\n" + CHECK_FIRST)
#: For a run that stopped under a fault, in the session it was already in.
CUT_OFF_BRIEF = (
    "Automatic message from canopy: your last run was cut off part way by a fault, and nobody "
    "asked for it to stop. Carry on with it and finish it.\n\n" + CHECK_FIRST)
#: For a run its Claude usage limit stopped, in the session it was already in.
#: `origin_ref` mark of a turn that carries on from one the usage limit cut: capped again, it is its person's move.
AFTER_CAP = "after_cap"
CAPPED_BRIEF = (
    "Automatic message from canopy: your last run stopped part way because this computer had reached "
    "its Claude usage limit, and nobody asked for it to stop. The limit has passed. Carry on with the "
    "work and finish it.\n\n" + CHECK_FIRST)
#: What a session moved with a cut run is told when somebody wrote before that run could go on.
WITHDRAWN_BRIEF = (
    "Your last run was cut off by a Claude usage limit, and a person has written here since: their message, not that "
    "run, says what happens next. Do not carry on with it unless they ask. Say briefly how far it got, and wait.")
#: And what a session is told when a person stopped or closed it on its way to another machine.
STOPPED_BRIEF = (
    "Your last run was cut off to move this conversation, and a person then stopped it: do not carry on with it "
    "unless they ask. Say briefly how far it got, and wait.")
#: And when somebody wrote in it on the way: their message is read before the work goes on, and may end it.
WROTE_BRIEF = (
    "Your last run was cut off to move this conversation, and somebody has written here since. Do nothing on that "
    "work yet: say briefly how far it got, and wait. Their message is next, and it decides. If it stops the work or "
    "asks for something else, do that. If it does neither, nobody has asked for the work to stop: answer them, then "
    "carry on with it and finish it.\n\n" + CHECK_FIRST)
#: The same when it was typed in the terminal: no turn follows it, and whoever typed is there to answer.
TYPED_BRIEF = (
    "Your last run was cut off to move this conversation, and a person has typed in its terminal since: what they "
    "typed, not that run, says what happens next. Do not carry on with it unless they ask. Say briefly how far it "
    "got, and wait.")
#: Said first where the session stays after all: what they wrote is a turn before this one.
WROTE_HERE = (
    "Somebody has written in this conversation since your last run was stopped. Read that first: if it ends the work "
    "below or asks for something else instead, do not carry on with it, and say so in one line.")
#: The CLI writes a step cut off by a stop as if a person had refused it, and tells the agent to stop and wait
#: (`REFUSED`): said here, or the agent takes canopy's stop for a no.
NOT_A_REFUSAL = (
    "If the conversation says the user did not want to proceed with the last step, or interrupted "
    "it, that was this stop. No person refused it, and its \"stop and wait for the user\" does not hold.")
#: Said in its place when the run also holds answers that may be a person's own no. `{ours}`: which are the stop's.
SOME_REFUSED = (
    "Some steps in the conversation read as refused or stopped by the user. {ours} Any other may be a person's own "
    "no, and it stays refused.")
OURS_NAMED = (
    "Canopy's stop did that only to the ones named below as under way: no person refused those, and \"stop "
    "and wait for the user\" does not hold for them.")
OURS_COUNTED = (
    "Canopy's stop did that only to what was running at the very end ({n}): no person refused that, and \"stop and wait "
    "for the user\" does not hold for it.")
OURS_UNKNOWN = "Nothing shows that canopy's stop did that to any of them."
REFUSED = "doesn't want to proceed with this tool use"
#: And its other words for a step that was not let through. Never taken for the stop's own.
NOT_LET_THROUGH = re.compile(r"doesn't want to (?:proceed with|take) this |\A\W*permission\b.{0,200}\bdenied", re.I | re.S)
#: For a run a fault or the usage limit ended: only calls that never got an answer are certain to be its doing.
UNANSWERED = (
    "{n} of its steps had no answer when the run ended, a subagent perhaps among them. What ended the run cut them off, "
    "not a person. What the conversation shows as refused or stopped by the user is not among them.")
MAY_START = (" You may start them again, a subagent too, once you have checked what each had done and that it is still "
             "needed.")
#: For a run a schedule or a rule started. Everything above it was written for a chat with a person in it.
NOBODY_HERE = (
    "A schedule or a rule started this run, not a person, so do not count on an answer here. Where a note above "
    "says to stop, to ask or to wait because part of the work did not come across, first see what the rest of "
    "this run needs. If what is missing is already pushed, or nothing left to do needs it, go on without it, "
    "leave the old copy alone, and name it in your closing message. If something left does need it, or you cannot "
    "tell whether an outside step happened, do not make it again and do not guess: finish what does not depend on "
    "it, then end, and say what is missing.")
#: How much of what was under way is named, and of each.
MAX_UNDER_WAY, MAX_STEP = 6, 200
MOVED = "move to this machine"
STAYED = "move, and then it did not move: you are still on the same machine"

ASK_BRIEF = (
    "{source} is being replaced, and this conversation was interrupted for that while it was "
    "waiting for a person's answer. Nothing else was in progress. Ask the question again now, "
    "with the same choices, and wait for the answer, unless the conversation shows it was already "
    "answered. If it asked for permission to take a step, take the same step again so permission "
    "is asked for again. Do nothing that depends on the answer until you have it.\n\n" + NOT_A_REFUSAL)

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
    text = BRIEF.format(source=source, moved=MOVED if moved else STAYED) + _named_cut(turn)
    if turn is not None and triggers.describe(turn):
        text += "\n\n" + NOBODY_HERE
    return _with_request(text, turn)


def _named_cut(turn: Turn | None) -> str:
    """For a run canopy stopped to move: what the stop cut off, by name; that no person refused it; and that it may be
    started again. The CLI writes an interruption whatever the run was doing, and the last rows may come late, so
    something is always said. What ran in the background is told apart: nothing here knows how one of those ended."""
    cut, background, refused, named = _cut(turn)
    text = "\n\n" + (_some_refused(len(cut), named) if refused else NOT_A_REFUSAL)
    if cut and named:
        text += ("\n\nThis was under way when it stopped, and the stop ended it, not a person." + MAY_START
                 + _listed(cut))
    if background and named:
        text += ("\n\nThe run had started this in the background, and it does not go on by itself. Canopy cannot tell "
                 "whether it had ended before, or whether somebody had stopped it: check, and start it again only if "
                 "it is still needed and nobody stopped it:" + _listed(background))
    return text


def what_was_cut(turn: Turn | None, *, stopped: bool = False, goes_on: bool = True) -> str:
    """The same for every other brief about a run that was cut off, `stopped` by canopy or ended by a fault or the usage
    limit: how many steps, never which. A prompt is shown to readers the tool rows are hidden from
    (`transcript_read.for_widget`). `goes_on`: whether the brief has the agent carry on."""
    cut, _background, refused, _named = _cut(turn, stopped=stopped)
    if stopped:
        text = _some_refused(len(cut), False) if refused else NOT_A_REFUSAL
    elif cut:
        text = UNANSWERED.format(n=len(cut))
    else:
        return ""
    if cut:
        text += MAY_START if goes_on else " Start none of it again unless they ask."
    return "\n\n" + text


def _some_refused(cut: int, named: bool) -> str:
    return SOME_REFUSED.format(ours=(OURS_NAMED if named else OURS_COUNTED.format(n=cut)) if cut else OURS_UNKNOWN)


def _listed(going: list[str]) -> str:
    more = len(going) - MAX_UNDER_WAY
    return "\n\n" + "\n".join(f"- {x}" for x in going[:MAX_UNDER_WAY]) + (f"\n- and {more} more" if more > 0 else "")


def _steps_of(turn: Turn) -> tuple[list[tuple[str, dict]], bool]:
    """(`turn`'s tool calls and answers in order, with a "cancel_requested" where it was asked to stop; whether its
    ledger holds them). A laptop's runner may only ship the transcript: then they are the rows since it was claimed."""
    events = list(turn.events.filter(kind__in=("tool_start", "tool_end", "cancel_requested")).order_by("seq")
                  .values_list("kind", "payload", "ts"))
    if turn.claimed_at is None or any(kind != "cancel_requested" for kind, _p, _ts in events):
        return [(kind, p or {}) for kind, p, _ts in events], True
    rows = Message.objects.filter(
        session_id=turn.home_session_id, created_at__gte=turn.claimed_at,
        role__in=(Message.TOOL_USE, Message.TOOL_RESULT)).order_by("turn_index")
    out = [(at, "tool_start" if role == Message.TOOL_USE else "tool_end",
            {**(content if isinstance(content, dict) else {}), "content": text})
           for role, content, text, at in rows.values_list("role", "content", "plaintext", "created_at")]
    out += [(ts, kind, {}) for kind, _p, ts in events]
    return [(kind, p) for _at, kind, p in sorted(out, key=lambda x: x[0])], False


def _cut(turn: Turn | None, *, stopped: bool = True) -> tuple[list[str], list[str], bool, bool]:
    """(the steps of `turn` its end cut off, subagents first; what it had started in the background, newest first;
    whether it holds an answer that may be a person's own no; whether the first two may be named).

    A person's no, their Esc and canopy's stop read the same. So an answer is the stop's only after canopy asked for the
    stop, and after any other end (not `stopped`) only a call that got no answer counts."""
    if turn is None:
        return [], [], False, True
    steps, answers, ours, refused, asked = {}, {}, set(), False, False
    found, named = _steps_of(turn)
    for kind, p in found:
        if kind == "cancel_requested":
            asked = True
        elif kind == "tool_start":
            steps[p.get("id")] = p
        else:
            sid, said = p.get("tool_use_id"), _text(p.get("content"))
            answers[sid] = None if p.get("is_error") else said   # None: it did not go through
            if p.get("is_error") and stopped and asked and REFUSED in said:
                ours.add(sid)
            elif p.get("is_error") and NOT_LET_THROUGH.search(said):
                refused = True
    halted = {str(given.get(k)) for p in steps.values() if p.get("name") in ("TaskStop", "KillShell", "KillBash")
              and isinstance(given := p.get("input"), dict) for k in ("task_id", "shell_id", "bash_id") if given.get(k)}
    helpers = {a.get("tool_use_id"): a for a in RunnerBinding.objects.filter(session_id=turn.home_session_id)
               .values_list("subagents", flat=True).first() or [] if isinstance(a, dict)}
    subagents, cut, background = [], [], []
    for sid, p in steps.items():
        given = p.get("input") if isinstance(p.get("input"), dict) else {}
        helper = p.get("name") in ("Agent", "Task")
        what = given.get("description") or given.get("command") or given.get("file_path") or ""
        line = "a subagent" if helper else str(p.get("name") or "a tool")
        line += f": {_line(what)}" if what else ""
        if sid not in answers or sid in ours:
            subagents.append(line) if helper else cut.append(f"the step {line}")
            continue
        said, a = answers[sid], helpers.get(sid) or {}
        # Its file never records a stop, so "running" says only that no end was seen.
        runs_on = (a.get("state") == "running" and (a.get("background") or given.get("run_in_background")) if helper
                   else given.get("run_in_background") or p.get("name") == "Monitor")
        if runs_on and said is not None and not any(x in said or x == a.get("agent_id") for x in halted):
            background.insert(0, line)
    return subagents + cut, background, refused, named


def _text(content) -> str:
    """An answer's words: a string, or the blocks a runner passes on as they came."""
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return str(content or "")


def _line(text) -> str:
    return redact.redact_text(" ".join(str(text).split()))[0][:MAX_STEP]


def _with_request(text: str, turn: Turn | None) -> str:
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


def still_theirs(session, turn) -> bool:
    """May work go on in the name of the person who asked for `turn`: they still have an account and, in a chat, may
    write there. A turn canopy itself sent names whoever answers for it, who need not be in the chat."""
    from . import access  # noqa: PLC0415 — access reaches the services stack

    person = turn.initiator_user
    if person is None:
        return True
    return person.is_active and (turn.initiator_kind != who.USER or turn.chat_session_id != session.pk
                                 or access.can_write(person, session))


def withdraw(h) -> None:
    """The move `h`, not settled yet, brings its session over and starts nobody: a person ended the
    work it was to carry on. Not saved. On a laptop, which cannot hold a parked session, it reports."""
    h.carry_on, h.brief = False, STOPPED_BRIEF
    h.quiet = h.target_runner is not None and h.target_runner.kind == Runner.CLOUD


def cut_at(h):
    """From when on somebody's message comes before the work the move `h` carries on with: when that run was asked
    to stop, else when the move began."""
    asked = (h.carries_on_from.events.filter(kind="cancel_requested").order_by("seq").first()
             if h.carries_on_from_id else None)
    return min(asked.ts, h.created_at) if asked is not None else h.created_at


def went_on_before(turn: Turn | None) -> bool:
    """Was `turn`, or a run it carries on from, already a second start of work that was cut off (after the usage limit,
    or after a fault)? One cut request is carried on once, on whatever machine."""
    seen = set()
    while turn is not None and turn.pk not in seen:
        seen.add(turn.pk)
        ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
        if ref.get(AFTER_CAP) or ref.get("fault_retry") == "resumed":   # `faults.RETRIED`, which imports this module
            return True
        before = ref.get(harness_services.CONTINUES)
        turn = Turn.objects.filter(pk=before).first() if before else None
    return False


def as_run(turn: Turn) -> tuple[dict, dict]:
    """(`origin_ref` keys, `enqueue_turn` arguments) that make a new turn work for
    whoever `turn` worked for, held to all it was held to (`repeat.again`). Its words are canopy's."""
    initiator, held = repeat.again(turn, canopys_words=True)
    was = turn.origin_ref or {}
    ref = {k: was[k] for k in ("agent_task", "on_behalf_of", "trigger_id", "trigger_name",
                               "trigger_kind") if was.get(k)}
    ref.update(held)
    if was.get("schedule_id") and not ref.get("trigger_id"):
        ref.update(trigger_id=was["schedule_id"], trigger_name=was.get("schedule_name", ""),
                   trigger_kind=triggers.CRON)
    if was.get("acts_as"):
        ref["acts_as"] = was["acts_as"]   # started in a lower role: it goes on in it
    return ref, {
        "continues": turn, "enqueued_by": turn.enqueued_by,
        "capability": turn_context.requested_of(turn),
        "initiator": dataclasses.replace(initiator, via=initiator.via or "transfer"),
    }


def where_it_is(session: Session, *, source: str, turn: Turn, question: str | None, key: str,
                wrote: bool = False) -> Turn:
    """Have a session that was cut off to be moved, and then was not moved, carry on
    where it is. `key` makes a repeat collapse onto the same turn. `wrote`: somebody has written here
    since it was stopped, which is read before this turn and may have ended the work."""
    prompt = brief(source=source, turn=turn, question=question, moved=False)
    return _here(session, turn=turn, key=key, prompt=f"{WROTE_HERE}\n\n{prompt}" if wrote else prompt)


def after_cut_off(session: Session, turn: Turn, *, ref: dict, capped: bool = False) -> Turn:
    """Have a session whose `turn` was cut off with nobody asking (`capped`: by its runner's usage
    limit) carry on where it is, once per cut-off turn. `ref` is added to the new turn's `origin_ref`."""
    return _here(session, turn=turn, key=turn.pk.hex,
                 prompt=_with_request((CAPPED_BRIEF if capped else CUT_OFF_BRIEF) + what_was_cut(turn), turn),
                 extra={**ref, **({AFTER_CAP: True} if capped else {})})


def _here(session: Session, *, turn: Turn, key: str, prompt: str, extra: dict | None = None) -> Turn:
    from .send import default_origin  # noqa: PLC0415 — cycle: send -> placement -> handoff -> this

    ref, asker = as_run(turn)
    binding = getattr(session, "runner_binding", None)
    return harness_services.enqueue_turn(
        session=session, origin=default_origin(session), initiator=asker.pop("initiator"),
        idempotency_key=f"carry-on:{session.pk.hex}:{key}",
        prompt=prompt,
        origin_ref={**ref, **(extra or {}), "chat_session_id": str(session.pk),
                    "thread_key": (binding.thread_key if binding is not None else "") or str(session.pk)},
        parent={"session": session}, **asker)[0]
