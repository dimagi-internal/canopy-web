"""A laptop that paused itself at its Claude usage cap: move off it what the pause holds up.

A laptop runner whose login hits a usage cap pauses itself until the reset the CLI
named (`runner hooks.pause_for_usage_limit`, `harness.runners.LAPTOP_CAP_PAUSE_PREFIX`).
A pause only stops claiming. A queued turn no session holds already routes elsewhere,
but a session's turns follow its binding (claim stickiness), so a conversation bound to
the laptop waited for the reset, hours for a weekly cap, with its message or its
scheduled run undone.

So each session on such a box that the pause **holds up** moves, through an ordinary
transfer (`transfer_requests.request` → `placement.transfer_session`, which carries its
work), to a runner its agent can run on that the laptop's owner administers: the leave's
own choice and rules (`runner_leave.candidates`, `runner_leave.pick`,
`runner_leave.authority`). Held up is one of:

* **a turn of it is queued** — a message, or the capped turn the box queued again
  (`harness.services.requeue_capped`): it runs on the target after the handoff;
* **a run still at work just before the cap that ended at it** (`RECENT`; the conversation
  ends in the CLI's API error or a usage-limit message, or the turn's note is one), once per
  request and only while nobody has written since (`person_wrote`): the
  turn on the target carries on with that work, as that run's asker (`carry_on.as_run`),
  so the work actually runs.

An idle session (nothing queued, nothing cut short) stays: nothing waits on it, and it
carries on there after the reset. These stay too, with the reason written on the session
(`STAY`, served as `SessionOut.held_why`) for the runner banner:

* a sensitive conversation (its files and transcript are never packed);
* one with a turn pinned to the laptop (somebody chose that box);
* one no runner its owner administers can take (its CLI, its sensitive-data floor), or
  that its owner may not move. If the cap cut its run part way, a person's chat carries on there
  by itself after the reset (`_carry_on_after_the_reset`).

It runs when the cap pause starts (`after_pause`), when a turn the box claimed ends or is
queued again for the cap (`after_turn`), and on the off-request clock (`tick`), the
backstop for a turn still running when the pause began. A person's own pause (no
`unpause_at`, or another note) moves nothing, and neither does a cloud box's: a cloud box
rotates its own credentials (`harness.runners.recheck_credentials`).
"""
from __future__ import annotations

import datetime as dt
import logging

from canopy_transcript.usage_limit import is_usage_limit
from django.db import transaction
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import runners as harness_runners
from apps.harness import sensitivity
from apps.harness import services as harness_services
from apps.harness.models import Runner, RunnerDrill, Turn

from . import access, carry_on, lifecycle, person_wrote, placement, runner_leave, staleness, transcript_read, transfer_requests
from .models import Message, Session

logger = logging.getLogger(__name__)

#: `Session.metadata` key: why this session stayed on its capped laptop —
#: `{"runner": <id>, "why": <text>, "at": <iso>}`. Read only while the session is still
#: bound to that runner and its cap pause still holds (`held_why`).
STAY = "cap_stay"

#: How long before the cap pause a run may last have been at work and still count as cut
#: short by it: the agent answers with the cap, the box pauses itself. However long it ran.
RECENT = dt.timedelta(minutes=15)

#: What the transfer turn of a session moved for a queued turn is told, after the
#: transfer preamble; the queued turn runs after it.
BRIEF = ("{source} hit its Claude usage cap and paused itself until {until}, so this "
         "conversation was moved here without anyone asking, to run what was waiting on it. "
         "Check the state above and wait.")

#: What the turn that carries on a run the cap cut short is told.
CARRY_BRIEF = (
    "{source} hit its Claude usage cap and paused itself until {until}, and the run it had just "
    "started ended at the cap: the agent answered with the usage limit, not the work. Nobody "
    "asked for the work to stop: do it now, here.\n\n"
    "First find out what was already done, from the conversation, the files and the outside "
    "systems themselves, before you repeat any step. Take most care with anything that reaches "
    "outside this machine (an email or message sent, a post, a merge, a payment, a record "
    "changed): if you cannot tell whether an outside step happened, say so and ask instead of "
    "repeating it.")


def is_cap_pause(runner: Runner) -> bool:
    """A laptop parked by its own usage cap, not by a person and not a cloud box."""
    return (runner.kind != Runner.CLOUD and runner.paused and runner.unpause_at is not None
            and (runner.paused_note or "").startswith(harness_runners.LAPTOP_CAP_PAUSE_PREFIX))


def held_why(session: Session, runner: Runner | None) -> str:
    """Why `session` stayed on its capped laptop `runner`, or "" (not capped, moved,
    or never tried)."""
    stay = (session.metadata or {}).get(STAY)
    if not isinstance(stay, dict) or runner is None or stay.get("runner") != str(runner.pk):
        return ""
    return str(stay.get("why") or "") if is_cap_pause(runner) else ""


# ---- the hooks -------------------------------------------------------------------

def after_pause(runner_id) -> None:
    """A runner was paused: if it is a laptop's cap, move what it holds up. Never raises."""
    try:
        sweep(runner_id)
    except Exception:  # noqa: BLE001 — a move is never worth a failed pause
        logger.exception("cap pause: could not move sessions off runner %s", runner_id)


def after_turn(turn_id, runner_id=None) -> None:
    """A turn ended, or was queued again for the cap (`runner_id`: the box that had
    claimed it, since the requeue let go of the claim): if its box is a capped laptop,
    move the turn's session now. Never raises."""
    try:
        turn = (Turn.objects.filter(pk=turn_id)
                .only("claimed_by_id", "chat_session_id", "canopy_session_id").first())
        sids = {turn.chat_session_id, turn.canopy_session_id} - {None} if turn else None
        runner_id = runner_id or (turn.claimed_by_id if turn else None)
        if not sids or runner_id is None or not _capped_laptops().filter(pk=runner_id).exists():
            return
        sweep(runner_id, session_ids=sids)
    except Exception:  # noqa: BLE001 — a move is never worth a failed close
        logger.exception("cap pause: moving after turn %s failed", turn_id)


def _capped_laptops():
    """Runners that may be capped laptops (`is_cap_pause` decides): the clock's query."""
    return Runner.objects.filter(paused=True, unpause_at__isnull=False).exclude(kind=Runner.CLOUD)


def tick() -> int:
    """The off-request clock's job: sweep every capped laptop. How many were swept."""
    n = 0
    for runner_id in _capped_laptops().values_list("pk", flat=True):
        try:
            if sweep(runner_id) is not None:
                n += 1
        except Exception:  # noqa: BLE001 — one box must not stop the rest
            logger.exception("cap pause: could not sweep runner %s", runner_id)
    return n


# ---- moving --------------------------------------------------------------------

def sweep(runner_id, *, session_ids=None) -> dict | None:
    """Move off a capped laptop every session its pause holds up. {session id: outcome}
    of the ones it acted on, or None when the runner is not a capped laptop."""
    runner = Runner.objects.filter(pk=runner_id).select_related("owner").first()
    if runner is None or not is_cap_pause(runner) or placement.is_leaving(runner):
        return None  # a leaving box is the leave's to empty
    rows = (Session.objects.filter(runner_binding__runner=runner, status=Session.ACTIVE)
            .select_related("agent", "runner_binding__runner"))
    if session_ids is not None:
        rows = rows.filter(pk__in=list(session_ids))
    out = {}
    for session in rows.order_by("created_at"):
        try:
            with transaction.atomic():
                result = move_one(runner, session)
        except Exception:  # noqa: BLE001 — one session must not stop the rest
            logger.exception("cap pause of %s: could not move session %s", runner.name, session.pk)
            continue
        if result is not None:
            out[str(session.pk)] = result
    return out


def move_one(runner: Runner, session: Session) -> dict | None:
    """Move `session` off capped `runner` if the pause holds it up: {"moved", to} or
    {"stayed", why}; None when nothing waits on it or a turn still drives it."""
    queued = Turn.objects.filter(chat_session=session, status=Turn.QUEUED)
    cut = None if queued.exists() else capped_run(runner, session)
    if cut is None and not queued.exists():
        _forget_stay(session)
        return None  # idle: it carries on here after the reset
    if placement.busy_reason(session):
        return None  # its turn's end (`after_turn`) or the clock moves it
    owner = runner.owner
    why = _stays_because(runner, session, queued)
    kind = ""
    if not why:
        kind, why = runner_leave.authority(owner, runner, session) if owner is not None else (
            "", f"{runner.name} has no owner to move it")
    target = None
    if not why:
        target, why, _later = runner_leave.pick(
            session, runner_leave.candidates(runner, owner, session, same_kind_first=False),
            tree_only=kind == runner_leave.EMPTYING, who=f"{owner.email or 'its owner'}")
    if target is None:
        if cut is not None:
            _carry_on_after_the_reset(session, cut)
        return _stay(session, runner, why)
    unread = kind == runner_leave.EMPTYING
    person = runner_leave._owner(session) if unread else None
    as_whom = ({"run_as": person, "note": f"{runner.name} hit its Claude usage cap: moved for its "
                "owner, who cannot read it",
                "initiator": (who.for_user(person, via="cap_pause", assurance="") if person is not None
                              else who.system(via="cap_pause"))} if unread else
               {"initiator": who.for_user(owner, via="cap_pause", assurance="")})
    until = f"{runner.unpause_at:%Y-%m-%d %H:%M} UTC"
    brief = (BRIEF.format(source=runner.name, until=until) if cut is None else
             CARRY_BRIEF.format(source=runner.name, until=until)
             + (f"\n\nThe run had been asked:\n\n{asked}" if (asked := carry_on.request_of(cut)) else ""))
    try:
        with lifecycle.acting(reason=f"{runner.name} hit its Claude usage cap"):
            _req, moved = transfer_requests.request(
                session=session, runner_value=str(target.pk), user=owner, brief=brief,
                cut_off=cut is not None, cut_off_turn=cut, **as_whom)
    except RuntimeError:
        return None  # a turn started in between: it moves when that one ends
    except (LookupError, ValueError, FileExistsError) as exc:
        return _stay(session, runner, str(exc))
    if moved is None:
        return _stay(session, runner, f"waiting on an administrator of {target.name} to approve the move")
    _forget_stay(session)
    logger.info("cap pause of %s: moved session %s to %s", runner.name, session.pk, target.name)
    return {"outcome": "moved", "to": target.name, "carried_on": cut is not None}


def _carry_on_after_the_reset(session: Session, cut: Turn) -> None:
    """Nowhere else can take a chat the cap cut part way: have it carry on where it is. The turn waits
    with its session for the paused laptop, and runs when the pause ends (or on another runner, if one
    can take the session before that)."""
    from . import faults  # noqa: PLC0415 — faults reaches feed, whose importers reach this module

    if faults.may_carry_on_here(session, cut):
        carry_on.after_cut_off(session, cut, ref={faults.RETRIED: "resumed"}, capped=True)


def _ended_near_the_pause(runner: Runner, session: Session, turn: Turn) -> bool:
    """Was `turn` still at work shortly before `runner`'s cap pause? A laptop's turn can read DONE as soon as its
    session opens, so what the engine did last counts too, but only while the conversation is still at that turn: a
    chat's turn ends with its answer, and a person working on in the terminal is not the turn."""
    since = runner.paused_at - RECENT
    if max(t for t in (turn.claimed_at, turn.finished_at) if t is not None) >= since:
        return True
    binding = getattr(session, "runner_binding", None)
    return (turn.chat_session_id != session.pk and binding is not None and binding.last_interacted_at is not None
            and binding.last_interacted_at >= since and _last_asked(session, turn) == ITS_OWN)


ITS_OWN, SOMEONE_ELSES = "its own", "someone else's"


def _last_asked(session: Session, turn: Turn) -> str:
    """Whose is the last thing asked in the conversation: `turn`'s, or a line a person wrote after it? "" when the
    transcript does not say."""
    ours = {turn.pk, *turn.riders.values_list("pk", flat=True)}
    asked = transcript_read._normalized_prompt(turn.prompt)
    for m in session.messages.filter(role=Message.USER).order_by("-turn_index")[:200]:
        at = person_wrote.written_at(m)
        if m.source_turn_id in ours or (
                m.source_turn_id is None and asked and transcript_read._normalized_prompt(m.plaintext) == asked
                and at <= turn.claimed_at + RECENT):
            return ITS_OWN
        if m.typed and at > turn.claimed_at:
            return SOMEONE_ELSES
    return ""


def capped_run(runner: Runner, session: Session) -> Turn | None:
    """The run of `session` that `runner` was still at just before its cap and that ended at
    the cap without doing its work, or None. Its work has not been carried on already.

    Locks the run: the laptop also reports it capped, which queues it again
    (`harness.services.requeue_capped_session`), and only one of the two may take it."""
    if runner.paused_at is None:
        return None
    turn = (staleness.driving_turns_of(session).filter(rides_turn__isnull=True, claimed_at__isnull=False)
            .order_by("-created_at").first())
    if turn is not None:
        turn = Turn.objects.select_for_update().filter(pk=turn.pk).first()
    if (turn is None or turn.claimed_by_id != runner.pk or turn.claimed_at is None
            or not _ended_near_the_pause(runner, session, turn)
            or turn.status not in (Turn.DONE, Turn.FAILED) or turn.job
            or carry_on.went_on_before(turn) or harness_services.carried_on(turn)
            or person_wrote.wrote_since(session, turn.created_at) or _last_asked(session, turn) == SOMEONE_ELSES
            or (turn.initiator_user is not None and not turn.initiator_user.is_active)
            # In a chat, somebody who may no longer write there has nothing more done there in their name.
            or (turn.chat_session_id == session.pk and turn.initiator_user is not None
                and not access.can_write(turn.initiator_user, session))
            or harness_services.stop_asked(turn) or harness_services.capped_before(turn)
            or RunnerDrill.objects.filter(turn=turn).exists()
            or Turn.objects.filter(**{f"origin_ref__{harness_services.CONTINUES}": str(turn.pk)}).exists()):
        return None
    return turn if ended_at_cap(session, turn) else None


def ended_at_cap(session: Session, turn: Turn) -> bool:
    """Did the agent answer `turn` with the usage limit rather than the work?"""
    if is_usage_limit(turn.result_note or ""):
        return True
    if transcript_read.ended_in_api_error(session.pk):
        return True
    binding = getattr(session, "runner_binding", None)
    tail = [m for m in transcript_read.tail_as_messages(session, binding)
            if m.role == Message.ASSISTANT and (m.plaintext or "").strip()]
    return bool(tail) and is_usage_limit(tail[-1].plaintext)


def _stays_because(runner: Runner, session: Session, queued) -> str:
    """Why `session` must not leave `runner` whoever moves it, or ""."""
    if sensitivity.is_sensitive(session):
        return ("a sensitive conversation is never moved off its machine for a usage cap: its "
                "files and transcript are not carried")
    if queued.filter(pinned_runner=runner).exists():
        return f"a turn in it is pinned to {runner.name}: somebody chose that machine for it"
    return ""


def _stay(session: Session, runner: Runner, why: str) -> dict:
    why = (why or "it could not move")[:300]
    was = (session.metadata or {}).get(STAY) or {}
    if was.get("runner") != str(runner.pk) or was.get("why") != why:
        from .services import _merge_metadata  # noqa: PLC0415 — services reaches placement

        _merge_metadata(session, {STAY: {"runner": str(runner.pk), "why": why,
                                         "at": timezone.now().isoformat()}})
    return {"outcome": "stayed", "why": why}


def _forget_stay(session: Session) -> None:
    if not (session.metadata or {}).get(STAY):
        return
    from .services import _merge_metadata  # noqa: PLC0415 — services reaches placement

    _merge_metadata(session, {STAY: None})
