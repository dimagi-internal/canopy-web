"""A person's yes, carried from their own turn into the work an agent dispatches from it.

The gap it closes: a person tells their agent "do all of this, deploy included", the agent
fans the work out to background turns, and every one of those children runs manual and reads
"It is NOT human approval" in its brief — set up to wait for a yes the person already gave.
The agent's word that the person agreed cannot fix that: a brief is machine-written, and a
child that believed it would let any agent mint approvals.

So the yes is canopy-web's to carry, never the agent's. A dispatch (`TurnIn.approved`, a
short scope) is accepted only when ALL of these hold (`check`):

* the request is made with the login canopy-web issued for one running turn of the
  dispatching agent, and that turn was started by a verified, active person
  (`turn_asker.of`: never a stored token, a finished or confined turn, or a chain);
* that person asked in that turn themselves — not a person an earlier dispatch carried, and not a turn whose
  words an agent's report or canopy wrote (`initiator.written_by`);
* the person's own yes counts for the TARGET agent's outbound: the agent's owner or an admin,
  or a verified asker holding `write` on a line that is not `manual_only` — the rule of
  `docs/architecture/access.md` § Turn mode, read from `turn_context.resolve_turn_context`.

An agent whose login cannot reach the target at all (it lives in another organisation) asks the
person instead, with an `agent.work_request` approval (`apps/approvals/kinds/agent_work_request.py`):
they read the whole brief and approve it with their passkey, and the turn it starts carries the
same record.

Then the child turn carries the record (`origin_ref[KEY]`, server-written: `services.enqueue_turn`
drops a client's copy), runs `auto` when the person may grant it (the existing dispatch-mode
rung, `turn_mode.requested`, re-checked at every claim), names the approval in its caller
envelope (`caller_context`) and in its brief's footer (`carry_into`), and the parent session
lists it, so the person sees what their yes was carried into (`carried_from`).
"""
from __future__ import annotations

from django.db.models import Q
from django.utils import timezone
from ninja.errors import HttpError

from . import initiator as who
from .dispatch_marker import APPROVED_BY_BUTTON_SENTENCE, APPROVED_SENTENCE, DISPATCH_MARKER, NOT_APPROVAL_SENTENCE
from .models import Turn

#: `Turn.origin_ref` key holding the carried approval. Written by the server alone.
KEY = "dispatch_approval"
#: How a work request's yes was given (the record's `given`): with their passkey, after reading the brief, or
#: by their words in a live conversation with the asking agent (`apps/approvals/live_yes.py`).
PASSKEY, IN_CONVERSATION = "passkey", "in_conversation"
#: With the Approve button on a request naming one act (`agent.outbound`): that act, by that agent, and no further.
BUTTON = "button"
#: What a yes given only in conversation never covers, however its scope reads.
NEVER_IN_CONVERSATION = ("deleting data, using or changing secrets, changing who has access to something, or "
                         "spending money")
SCOPE_MAX = 300


def clean_scope(raw: str) -> str:
    scope = " ".join((raw or "").split())
    if not scope:
        raise HttpError(422, "approved names no scope: say in a few words what the person approved")
    if len(scope) > SCOPE_MAX:
        raise HttpError(422, f"approved is at most {SCOPE_MAX} characters")
    if "<!--" in scope or "-->" in scope:
        raise HttpError(422, "approved may not hold an HTML comment")
    return scope


def check(request, payload, agent) -> dict | None:
    """The approval this dispatch carries, as the record the child turn stores, or None when it
    declares none. Raises HttpError (422 for a shape it can never take, 403 for who may not)."""
    if payload.approved is None:
        return None
    scope = clean_scope(payload.approved)
    if agent is None:
        raise HttpError(422, "approved applies only to an agent turn (agent_slug), not a project")
    if payload.origin == Turn.ORIGIN_EMAIL:
        raise HttpError(422, "approved cannot be carried on an email turn")
    from . import turn_asker  # noqa: PLC0415 — turn_asker -> turn_agent_tokens -> services

    ob = turn_asker.of(request.user)
    if ob is None or ob.limited:
        raise HttpError(403, f"approved is refused: {_why_nobody(request, agent)}")
    may_auto, why = _covers(ob, agent)
    if why:
        raise HttpError(403, f"approved is refused: {why}")
    turn_asker.note(ob, f"carry {ob.user.email}'s approval into {agent.slug}'s turn: {scope}")
    return record(ob.user, parent_turn=ob.turn.pk, dispatched_by=ob.agent.slug, scope=scope, auto=may_auto)


def _covers(ob, agent) -> tuple[bool, str]:
    """(may grant auto, "") when the yes of the person `ob` works for carries into a turn of `agent`, else
    (False, the one condition that failed)."""
    from .caller_context import is_verified  # noqa: PLC0415 — caller_context reads this module for the envelope

    parent = ob.turn
    if given_in_conversation(of_turn(parent)):
        return False, (
            f"{ob.user.email} gave the yes this turn carries in a conversation with another "
            "agent, so it covers this turn's own work and goes no further. Dispatch without it, or ask them")
    if (of_turn(parent) or {}).get("given") == BUTTON:
        return False, (
            f"{ob.user.email} approved one act of {ob.agent.slug}'s with the Approve button, so that yes goes no "
            f"further. {_ASK_THEM}")
    if (parent.initiator_kind != who.USER or parent.initiator_user_id != ob.user.pk
            or who.written_by(parent) is not None or not is_verified(parent)):
        return False, (
            f"{ob.user.email} did not ask in the turn this login serves (it "
            "was itself dispatched for them, or started by a report or a message canopy wrote), so "
            f"their yes was not given here. Only the turn the person spoke in can carry it. {_ASK_THEM}")
    may_auto, own_yes = standing(agent, ob.user)
    if not own_yes:
        return False, (
            f"{ob.user.email}'s yes does not approve {agent.slug}'s outbound "
            f"actions — that takes {agent.slug}'s owner or an admin, or an editor whose line is "
            "not manual-only. Dispatch without it, or file an `agent.outbound` approval")
    return may_auto, ""


#: The way on when no login or turn of this work can carry a yes.
_ASK_THEM = ("Dispatch without `approved`. When the work reaches the act that needs a yes, the agent doing it files an "
             "`agent.outbound` approval (`file_approval`) from its own session: the person presses Approve on those "
             "exact words, and canopy brings the yes to that session")
#: The one condition that failed (`turn_asker.Refused.code`) -> what it is, and the one step that works.
_NOBODY = {
    "not_a_turn_login": (
        "this request came on a stored token or another login, not the one canopy-web issued for the turn the person "
        "spoke in. Send the same dispatch from inside that turn, on its own login: `canopy whoami` says which "
        "login this session has"),
    "lower_role": ("this request asked to run in a lower role (acts_as), which carries nobody's yes. Send the same "
                   "dispatch without acts_as"),
    "turn_over": ("the turn this login serves is no longer running, so its person's yes went with it. Send the same "
                  "dispatch from the turn their next message starts"),
    "confined": f"this turn is confined to what its caller may ask, so it carries nobody's yes. {_ASK_THEM}",
    "other_agent": ("the turn this login serves runs for another agent. Send the same dispatch on the login of the "
                    "turn the person spoke in"),
    "no_person": f"the turn this login serves was not started by a person, so there is no yes to carry. {_ASK_THEM}",
    "not_verified": ("the person who started this turn is not verified there, so canopy cannot vouch that the yes is "
                     f"theirs. {_ASK_THEM}"),
}


#: Which login these tools (MCP) use is fixed when the session connects; the command line uses the turn's own.
_BY_COMMAND = ". The canopy command line signs in with it: `canopy agent dispatch --slug {slug} --approved \"...\"`"


def _why_nobody(request, agent) -> str:
    """Which one condition kept this request from being made for a person, and what would work."""
    from . import turn_asker  # noqa: PLC0415 — as `check`

    cred = getattr(request, "auth_credential", None) or getattr(request.user, turn_asker.CREDENTIAL_ATTR, None)
    try:
        turn_asker.check(request.user, cred, session_login_live=True)
    except turn_asker.Refused as exc:
        if (why := _NOBODY.get(exc.code)) is not None:
            by_command = exc.code == turn_asker.NOT_A_TURN_LOGIN and getattr(request, "via_mcp", False)
            return why + (_BY_COMMAND.format(slug=agent.slug) if by_command else "")
    return f"canopy-web could not tell which person this request is made for. {_ASK_THEM}"


def record(person, *, parent_turn, dispatched_by: str, scope: str, auto: bool, given: str = "") -> dict:
    """The record a child turn stores of `person`'s yes. Its callers have checked the yes: `check`
    (given in the running turn) and the `agent.work_request` approval (given with their passkey, or in a live
    conversation: `given`)."""
    return {"user_id": person.pk, "email": person.email, "parent_turn": str(parent_turn),
            "dispatched_by": dispatched_by, "scope": scope, "at": timezone.now().isoformat(),
            "auto": auto, **({"given": given} if given else {})}


def standing(agent, person) -> tuple[bool, bool]:
    """(may grant auto, their own yes approves outbound) for `person` on `agent`, from THE rule."""
    from apps.agents import roles, turn_context  # noqa: PLC0415 — agents imports this package

    ctx = turn_context.for_asker(agent, person, verified=True, channel="api")
    if ctx.refused or ctx.access != turn_context.FULL:
        return False, False
    may_auto = ctx.review.may_request_auto
    writes = roles.WRITE in ctx.standing.permissions and not ctx.review.manual_only
    return may_auto, bool(may_auto or writes)


def of_turn(turn) -> dict | None:
    """The approval `turn` carries (`check`'s record), or None."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    rec = ref.get(KEY)
    if not isinstance(rec, dict) or not rec.get("user_id") or not rec.get("scope") or rec.get("stopped_at"):
        return None
    return rec


def given_in_conversation(rec: dict | None) -> bool:
    return bool(rec) and rec.get("given") == IN_CONVERSATION


def give(turn, rec: dict) -> None:
    """Record `rec` on `turn`, just made in this same transaction by a send, which carries no record of its own."""
    turn.origin_ref = {**(turn.origin_ref or {}), KEY: dict(rec)}
    turn.save(update_fields=["origin_ref"])


def withdraw(turn) -> None:
    """The person stopped this work: the yes `turn` carries no longer counts (`of_turn`). The record stays."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if isinstance(ref.get(KEY), dict):
        turn.origin_ref = {**ref, KEY: {**ref[KEY], "stopped_at": timezone.now().isoformat()}}
        turn.save(update_fields=["origin_ref"])


def statement(rec: dict) -> str:
    if rec.get("given") == BUTTON:
        return f"approved by {rec.get('email', '')} with the Approve button for: {rec.get('scope', '')}"
    how = " (in conversation, without a passkey)" if given_in_conversation(rec) else ""
    return (f"approved by {rec.get('email', '')} in turn {rec.get('parent_turn', '')}{how} "
            f"for: {rec.get('scope', '')}")


def carry_into(prompt: str, rec: dict | None) -> str:
    """`prompt` with its footer telling the truth about the approval it carries: the
    "NOT human approval" sentence replaced by the recorded one, or — a brief stamped by
    nobody, or another way — the recorded one added beside the dispatch marker."""
    if not rec or not (prompt or "").strip():
        return prompt
    said = (APPROVED_BY_BUTTON_SENTENCE if rec.get("given") == BUTTON else APPROVED_SENTENCE).format(
        email=rec["email"], turn=rec["parent_turn"], scope=rec["scope"])
    if given_in_conversation(rec):
        said += (" They gave it in a live conversation with the agent that sent this, without a passkey, so it never "
                 f"covers {NEVER_IN_CONVERSATION}: ask them for those.")
    if NOT_APPROVAL_SENTENCE in prompt:
        return prompt.replace(NOT_APPROVAL_SENTENCE, said)
    if DISPATCH_MARKER in prompt:
        head, _, tail = prompt.partition(DISPATCH_MARKER)
        return f"{head.rstrip()}\n— {said}\n{DISPATCH_MARKER}{tail}"
    return f"{prompt.rstrip()}\n\n— {said}"


def envelope(turn) -> dict | None:
    """The caller envelope's `dispatch_approval` block, or None."""
    rec = of_turn(turn)
    if rec is None:
        return None
    return {"approved_by": rec.get("email", ""), "parent_turn": rec.get("parent_turn", ""),
            "dispatched_by": rec.get("dispatched_by", ""), "scope": rec["scope"], "at": rec.get("at", ""),
            "statement": statement(rec), "given": rec.get("given", ""),
            "covers": ("outbound actions within `scope` only, as that person's own yes; anything "
                       "outside it still needs a person's sign-off"
                       + (f". It was given in conversation, without a passkey, so it never covers {NEVER_IN_CONVERSATION}"
                          if given_in_conversation(rec) else ""))}


def carried_from(session, limit: int = 50) -> list[dict]:
    """The approvals carried out of `session`'s turns, newest first — what its person sees on
    their own conversation. Matched by the record's own parent turn as well as the lineage
    columns, so a dispatch that named no parent is listed too."""
    from apps.canopy_sessions import staleness  # noqa: PLC0415 — canopy_sessions imports this package

    own = [str(pk) for pk in staleness.driving_turns_of(session).values_list("pk", flat=True)[:500]]
    rows = (Turn.objects.filter(Q(parent_session=session) | Q(**{f"origin_ref__{KEY}__parent_turn__in": own}))
            .filter(origin_ref__has_key=KEY).select_related("agent").order_by("-created_at")[:limit])
    out = []
    for t in rows:
        rec = of_turn(t)
        if rec is None:
            continue
        out.append({"turn_id": t.pk, "agent_slug": t.agent.slug if t.agent_id else "",
                    "approved_by": rec.get("email", ""), "dispatched_by": rec.get("dispatched_by", ""),
                    "scope": rec["scope"], "at": t.created_at})
    return out
