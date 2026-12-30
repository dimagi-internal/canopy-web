"""Tokens: what each box's Claude Code sessions spent, as the box reports it — the
ONE path tokens reach canopy-web.

A box scans its own transcripts in the repos canopy names for it (`scope`) with
`canopy_transcript.scan_usage` and posts per-session, per-UTC-day totals, no content
(`POST /runners/{id}/usage` → `record`). Each session is matched to canopy's own
record of that Claude session (`_match`) and attributed from it — its workspace,
agent or repository, and person. One canopy has no record of — a session the
person's machine never sent up — is not kept: canopy counts only the sessions it
was sent, and never reaches down for the others.

The same report writes the metering record (`apps/events/metering.py`): the spend per turn
and model, whose it was, and its list price.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import DataError, IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.agents.credentials.delegations import agent_repo
from apps.canopy_sessions.models import RunnerBinding
from apps.events import activity, metering
from apps.events.models import SessionUsage

from .models import Turn
from .routing import agents_routed_to

logger = logging.getLogger(__name__)

_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def scope(runner) -> list[str]:
    """The repos canopy knows for this box — the only ones it scans: the projects
    it declares, and the agents it serves (by slug and by repo name)."""
    names = set(runner.project_names())
    for agent in agents_routed_to(runner):
        names.add(agent.slug)
        repo = agent_repo(agent)
        if repo:
            names.add(repo.split("/", 1)[1])
    return sorted(n for n in names if n)


def _is_owners(turn, runner) -> bool:
    person = activity.turn_actor(turn)
    return person is not None and person.pk == runner.owner_id


def _match(claude_session: str, runner):
    """(canopy Session, Turn, binding) that recorded this Claude session, any may be None: a binding's
    `transcript_id` (laptop sessions), a turn's `session_key` or `cli_session_id` (cloud turns and
    agents' close-outs), one this box ran first, then its owner's. A turn says it best: a binding that names
    the same Claude session for another conversation is not believed."""
    binding = (RunnerBinding.objects.select_related("session", "session__agent", "session__created_by")
               .filter(transcript_id=claude_session).first())
    ran = Turn.objects.select_related("agent", "chat_session", "chat_session__agent", "canopy_session",
                                      "initiator_user", "enqueued_by").order_by("-created_at")
    turns = [*ran.filter(session_key=claude_session), *ran.filter(cli_session_id=claude_session)]
    if len(turns) > 1:
        served = {a.pk for a in agents_routed_to(runner)}
        turns.sort(key=lambda t: (t.claimed_by_id != runner.pk, not _is_owners(t, runner), t.agent_id not in served))
    turn = turns[0] if turns else None
    if turn is None:
        return (binding.session if binding is not None else None), None, binding
    session = turn.home_session
    if binding is not None and session is None and binding.runner_id and binding.runner_id == turn.claimed_by_id:
        session = binding.session
    if binding is not None and (session is None or binding.session_id != session.pk):
        binding = None
    return session, turn, binding


def _turns(claude_session: str, session, turn) -> list[Turn]:
    """Every turn that ran in this Claude session, in the order a box claimed them: named by it, or in the
    conversation it holds."""
    ran = Q()
    if turn is not None:  # by its agent too: that is what the index is on
        ran |= Q(agent=turn.agent_id, session_key=claude_session) | Q(agent=turn.agent_id, cli_session_id=claude_session)
    if session is not None:
        ran |= Q(chat_session=session) | Q(canopy_session=session)
    if not ran:
        return []
    turns = list(Turn.objects.filter(ran, claimed_at__isnull=False)
                 .select_related("chat_session", "canopy_session", "initiator_user", "enqueued_by",
                                 "initiator_contact__app").order_by("claimed_at"))
    if turn is None or turn.agent_id:
        return turns
    # A project's turn has no agent to tell it by: another person's that names the same Claude session is not of it.
    here, person = getattr(session, "pk", None), activity.turn_actor(turn)
    return [t for t in turns if here and here in (t.chat_session_id, t.canopy_session_id)
            or activity.turn_actor(t) == person]


def _ran_it(runner, session, turn, binding, turns: list[Turn], held: list[SessionUsage]) -> bool:
    """Whether this box may say what the session spent: it holds the session, handed it over, or ran a turn of
    it, or is that same machine enrolled again. People are charged from the answer, so no other box's word is
    taken: a session no box is known to have had is counted only from its own person's machine or one that
    serves its agent, and one already counted is changed only by the box that counted it or one that ran the
    same conversation."""
    if held and _same_box(runner, {r.runner_id for r in held}):
        return True
    boxes = {t.claimed_by_id for t in turns}
    if binding is not None:
        boxes |= {binding.runner_id, binding.transferred_from_id}
    boxes.discard(None)
    if not boxes:
        person = activity.turn_actor(turn) if turn is not None else session.created_by if session is not None else None
        agent = turn.acting_agent if turn is not None else session.agent if session is not None else None
        if not (person is not None and person.pk == runner.owner_id
                or agent is not None and any(a.pk == agent.pk for a in agents_routed_to(runner))):
            return False
    elif not _same_box(runner, boxes):
        return False
    here = {session.pk} if session is not None else set()
    for t in turns:  # a mail thread's turn names two: the thread's conversation and the one doing the work
        if here & {t.chat_session_id, t.canopy_session_id}:
            here |= {t.chat_session_id, t.canopy_session_id} - {None}
    # Rows of no conversation say nothing that ties another box to them, so only the box that counted them may.
    return all(r.session_id in here for r in held)


def _same_box(runner, boxes: set) -> bool:
    if runner.pk in boxes:
        return True
    return bool(runner.host and runner.owner_id) and type(runner).objects.filter(
        pk__in=boxes - {None}, host=runner.host, owner_id=runner.owner_id).exists()


def _attribution(runner, repo: str, session, turn) -> dict | None:
    """Whose this usage is, or None when canopy has no record of it. A turn says it
    best (its tenant, agent, and the person who asked); a session next (its
    workspace, agent, creator)."""
    if turn is not None and turn.tenant_slug:
        agent = turn.acting_agent
        return {"workspace_id": turn.tenant_slug, "session": session, "agent": agent,
                "project": "" if agent else (activity.repo_of(turn=turn) or repo),
                "user": activity.turn_actor(turn) or (None if turn.initiator_agent else getattr(runner, "owner", None)),
                "asked_by_agent": turn.initiator_agent or ""}
    if session is not None:
        return {"workspace_id": session.workspace_id, "session": session, "agent": session.agent,
                "project": "" if session.agent_id else (session.project or repo),
                "user": session.created_by or getattr(runner, "owner", None)}
    return None


def record(runner, sessions: list[dict]) -> dict:
    """Store a box's report: each session's days replace what was held for it. A
    session canopy has no record of is dropped, never kept, and named in the answer (`unknown`): its
    record may come after the report, so the box sends it again (`usage_scan.send_report`). Each session
    is stored on its own: one that cannot be is named there too, and never holds up the rest."""
    stored = matched = 0
    unknown: list[str] = []
    for s in sessions:
        cs = str(s.get("claude_session") or "")[:64]
        days = [d for d in (s.get("days") or []) if d.get("day")]
        if not cs or not days:
            continue
        try:
            with transaction.atomic():
                n = _record_one(runner, cs, days, s)
        except (ValueError, TypeError, OverflowError, DataError, IntegrityError):  # an outage still fails the report
            logger.exception("usage report from %s: could not store %s", runner.name, cs)
            n = None
        if n is None:
            unknown.append(cs)
            continue
        matched += 1
        stored += n
    type(runner).objects.filter(pk=runner.pk).update(usage_reported_at=timezone.now())
    logger.info("usage report from %s: %d session(s), %d known, unknown: %s", runner.name, len(sessions), matched,
                ", ".join(unknown[:20]) or "none")
    return {"stored": stored, "matched": matched, "unknown": unknown}


def _record_one(runner, cs: str, days: list[dict], s: dict) -> int | None:
    """How many days were stored, or None when canopy has no record of the session on this box."""
    session, turn, binding = _match(cs, runner)
    repo = str(s.get("repo") or "")[:100]
    who = _attribution(runner, repo, session, turn)
    turns = _turns(cs, session, turn)
    held = list(SessionUsage.objects.select_for_update().filter(claude_session=cs))
    if who is None or not _ran_it(runner, session, turn, binding, turns, held):
        return None
    last_at = metering.when(s.get("last_at"))
    if last_at and last_at > timezone.now() + dt.timedelta(minutes=10):
        last_at = None  # a clock that is wrong must not make every later report look old
    if last_at and any(r.last_at and r.last_at > last_at for r in held):
        return 0  # an older copy of the session's transcript, left where it first ran
    agent = who["agent"]
    common = dict(
        runner=runner, repo=repo, first_at=metering.when(s.get("first_at")), last_at=last_at,
        workspace_id=who["workspace_id"], session=who["session"], agent=agent,
        agent_slug=agent.slug if agent is not None else "", project=(who["project"] or "")[:100],
        user=who["user"],
    )
    kept = []
    for d in days:
        day = dt.date.fromisoformat(str(d["day"])[:10])
        kept.append(day)
        SessionUsage.objects.update_or_create(
            claude_session=cs, day=day,
            defaults={**common, **{k: int(d.get(k) or 0) for k in _TOKENS},
                      "messages": int(d.get("messages") or 0), "model": str(d.get("model") or "")[:100]})
    SessionUsage.objects.filter(claude_session=cs).exclude(day__in=kept).delete()
    metering.write_session(cs, s, turns=turns, base={
        k: common[k] for k in ("workspace_id", "session", "agent", "agent_slug", "user")}
        | {"asked_by_agent": who.get("asked_by_agent", "")})
    return len(days)
