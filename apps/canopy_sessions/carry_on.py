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
import datetime as dt

from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.agents import turn_context
from apps.common import redact
from apps.harness import initiator as who
from apps.harness import repeat, sensitivity, triggers
from apps.harness import services as harness_services
from apps.harness.models import Runner, Turn, TurnEvent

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
#: Said in its place when some answers read as refused and were not the stop's own: they may be a person's.
SOME_REFUSED = (
    "Some steps in the conversation read as refused or stopped by the user. Canopy's stop did that only to the ones "
    "named below, if any: no person refused those, and \"stop and wait for the user\" does not hold for them. Any "
    "other may be a person's own no, and it stays refused.")
REFUSED = "doesn't want to proceed with this tool use"
#: What the CLI adds to `REFUSED` when the step was running. A person's no comes before a step runs.
WAS_RUNNING = "was stopped while running"
#: For a run a schedule or a rule started. Everything above it was written for a chat with a person in it.
NOBODY_HERE = (
    "A schedule or a rule started this run, not a person, so do not count on an answer here. Where a note above "
    "says to stop, to ask or to wait because part of the work did not come across, first see what the rest of "
    "this run needs. If what is missing is already pushed, or nothing left to do needs it, go on without it, "
    "leave the old copy alone, and name it in your closing message. If something left does need it, or you cannot "
    "tell whether an outside step happened, do not make it again and do not guess: finish what does not depend on "
    "it, then end, and say what is missing.")
#: For an idle chat that was moved while its background subagents worked. Its brief says report and wait.
IDLE_HELPERS = (
    "These were still at work in the background on the old machine. The move stopped them, no person did, and they do "
    "not go on by themselves. Say in your reply that they stopped. Do not start them again on your own: do it only if "
    "a message from the person asks for that work and it is not done.")
#: How lately a subagent's file must have grown before the move for it to count as at work. One step of it can be long.
AT_WORK = dt.timedelta(minutes=30)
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
    text = BRIEF.format(source=source, moved=MOVED if moved else STAYED) + what_was_cut(turn, stopped=True)
    if turn is not None and triggers.describe(turn):
        text += "\n\n" + NOBODY_HERE
    return _with_request(text, turn)


#: The ledger's and the transcript's names for a tool call and its answer.
_STEP = {"tool_start": "tool_start", "tool_use": "tool_start", "tool_end": "tool_end", "tool_result": "tool_end"}


def what_was_cut(turn: Turn | None, *, stopped: bool = False, goes_on: bool = True) -> str:
    """What a brief adds about the steps and subagents that ended with `turn`: which they were, that no person
    refused them, and that they may be started again. "" when nothing was cut, unless canopy `stopped` the run:
    the CLI then writes that the user interrupted it whatever it was doing, and the last rows may come late. `goes_on`: whether the brief has the agent carry on."""
    going, refused = _cut_and_refused(turn)
    if not (going or stopped):
        return ""
    text = f"\n\n{SOME_REFUSED if refused else NOT_A_REFUSAL}"
    if going:
        text += "\n\nThis was under way when it stopped, and the stop ended it, not a person. " + (
            "You may start it again, a subagent too: first check what each had done and whether it ended before or "
            "still runs, then start again what is still needed:" if goes_on else
            "Name it when you say how far the run got, and start none of it again unless they ask:") + _listed(going)
    return text


def _listed(going: list[str]) -> str:
    more = len(going) - MAX_UNDER_WAY
    return "\n\n" + "\n".join(f"- {x}" for x in going[:MAX_UNDER_WAY]) + (f"\n- and {more} more" if more > 0 else "")


def idle_helpers(h) -> str:
    """What the prompt of an idle chat's move `h` adds: the background subagents that were at work when it moved, which
    stop with the old machine. "" when none was. It only tells: an idle chat starts nothing by itself."""
    rows = {a["tool_use_id"]: a for a in _running(h.session_id)
            if a.get("background") and (at := parse_datetime(a.get("updated_at") or "")) and at > h.created_at - AT_WORK}
    if not rows:
        return ""
    # One from before an earlier move stopped then.
    before = (h.session.handoffs.filter(created_at__lt=h.created_at).exclude(pk=h.pk)
              .values_list("created_at", flat=True).order_by("-created_at").first())
    calls, refused, halted = set(), set(), set()
    for role, content, text in h.session.messages.filter(
            Q(role=Message.TOOL_USE, content__id__in=list(rows)) | Q(role=Message.TOOL_USE, content__name="TaskStop")
            | Q(role=Message.TOOL_RESULT, content__tool_use_id__in=list(rows))).values_list(
                "role", "content", "plaintext"):
        if role == Message.TOOL_RESULT:
            refused |= {content["tool_use_id"]} if content.get("is_error") or REFUSED in text else set()
        elif content.get("id") in rows:
            calls.add(content["id"])
        else:
            halted.add(_halts(content))
    going = [_subagent(a) for sid, a in rows.items()
             if sid in calls - refused and a.get("agent_id") not in halted
             and not (before and parse_datetime(a.get("started_at") or "") <= before)
             and not _stopped_since(h.session_id, a, h.created_at)]
    return f"\n{IDLE_HELPERS}{_listed(going)}\n" if going else ""


def _running(session_id) -> list[dict]:
    """The session's subagents its runner reports as running. Their files record no stop, so one that a person
    stopped, or that died, reads so for good: never name one on this alone."""
    return [a for a in RunnerBinding.objects.filter(session_id=session_id).values_list("subagents", flat=True).first()
            or [] if isinstance(a, dict) and a.get("state") == "running" and a.get("tool_use_id")]


def _subagent(a: dict) -> str:
    return f"a subagent: {_line(a.get('description') or a.get('agent_type') or 'no description')}"


def _halts(call: dict) -> str:
    """The task a `TaskStop` call stops, or ""."""
    given = call.get("input") if isinstance(call.get("input"), dict) else {}
    return str(given.get("task_id") or "") if call.get("name") == "TaskStop" else ""


def _stopped_since(session_id, a: dict, until) -> bool:
    """May the background subagent `a` have been stopped between its start and `until`: a stop was asked for, somebody
    interrupted the session, or a run failed under it? Also when its start is not known."""
    from apps.events.models import Event  # noqa: PLC0415 — only a brief needs it

    from . import lifecycle  # noqa: PLC0415 — as above

    since = parse_datetime(a.get("started_at") or "")
    if since is None:
        return True
    turns = Turn.objects.filter(sensitivity.turns_of_q(session_id))
    return (TurnEvent.objects.filter(turn__in=turns, kind="cancel_requested", ts__gte=since, ts__lt=until).exists()
            or turns.filter(status=Turn.FAILED, finished_at__gte=since, finished_at__lt=until).exists()
            or Event.objects.filter(kind=lifecycle.STOP_REQUESTED, payload__session=str(session_id),
                                    first_seen_at__gte=since, first_seen_at__lt=until).exists()
            or Message.objects.filter(session_id=session_id, role=Message.USER, created_at__gte=since,
                                      created_at__lt=until, plaintext__startswith="[Request interrupted").exists())


def under_way(turn: Turn | None) -> list[str]:
    """What stopped with `turn`: the subagents still working, the steps cut off part way, and what it had started
    in the background, newest first."""
    return _cut_and_refused(turn)[0]


def _steps_of(turn: Turn) -> list[tuple[str, dict]]:
    """`turn`'s tool calls and answers in order, and a "cancel_requested" where it was asked to stop: its ledger's,
    or, for a laptop whose runner only ships the transcript, the rows that came since it was claimed."""
    events = list(turn.events.filter(kind__in=(*_STEP, "cancel_requested")).order_by("seq")
                  .values_list("kind", "payload", "ts"))
    if turn.claimed_at is None or any(kind in _STEP for kind, _p, _ts in events):
        return [(_STEP.get(kind, kind), p or {}) for kind, p, _ts in events]
    rows = Message.objects.filter(
        session_id=turn.home_session_id, created_at__gte=turn.claimed_at,
        role__in=(Message.TOOL_USE, Message.TOOL_RESULT)).order_by("turn_index")
    out = [(at, _STEP[role], {**(content if isinstance(content, dict) else {}), "content": text})
           for role, content, text, at in rows.values_list("role", "content", "plaintext", "created_at")]
    out += [(ts, kind, {}) for kind, _p, ts in events]
    return [(kind, p) for _at, kind, p in sorted(out, key=lambda x: x[0])]


def _cut_and_refused(turn: Turn | None) -> tuple[list[str], bool]:
    """(`under_way`, whether a person refused a step of `turn`). Both read the same in the transcript: a refusal is
    the stop's own only after the run was asked to stop, or when a run that failed ends on it and it says the step was
    running."""
    if turn is None:
        return [], False
    steps, ends, stopped = {}, set(), False
    by_stop, refused, last = set(), set(), {}   # `last`: refusals nothing has followed yet
    for kind, p in _steps_of(turn):
        if kind == "cancel_requested":
            stopped = True
        elif kind == "tool_start":
            steps[p.get("id")] = p
            refused |= set(last)
            last = {}
        else:
            sid, said = p.get("tool_use_id"), str(p.get("content"))
            ends.add(sid)
            if p.get("is_error") and REFUSED in said:
                if stopped:
                    by_stop.add(sid)
                else:
                    last[sid] = said
    ours = {sid for sid, said in last.items() if WAS_RUNNING in said} if turn.status == Turn.FAILED else set()
    by_stop |= ours
    refused |= set(last) - ours
    running = {a["tool_use_id"]: a for a in _running(turn.home_session_id)}
    halted = {_halts(p) for p in steps.values()}
    until = (turn.events.filter(kind="cancel_requested").order_by("seq").values_list("ts", flat=True).first()
             or turn.finished_at or timezone.now())
    subagents, cut, background = [], [], []
    for sid, p in steps.items():
        if sid in refused:
            continue
        given = p.get("input") if isinstance(p.get("input"), dict) else {}
        a, open_ = running.get(sid), sid not in ends or sid in by_stop
        if p.get("name") in ("Agent", "Task") and not open_:
            # Its call was answered: only one in the background can still have been at work.
            if (a and (a.get("background") or given.get("run_in_background")) and a.get("agent_id") not in halted
                    and not _stopped_since(turn.home_session_id, a, until)):
                subagents.append(_subagent(a))
            continue
        in_background = bool(given.get("run_in_background")) or p.get("name") == "Monitor"
        if not (open_ or in_background):
            continue
        what = given.get("description") or given.get("command") or given.get("file_path") or ""
        line = str(p.get("name") or "a tool") + (f": {_line(what)}" if what else "")
        if a:
            subagents.append(_subagent(a))
        elif in_background:
            background.insert(0, f"in the background, {line}")
        else:
            cut.append(f"the step {line}")
    return subagents + cut + background, bool(refused)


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
