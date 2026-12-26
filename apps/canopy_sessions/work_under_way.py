"""The work an agent already has running on some code, told to a turn canopy is about to start on it.

canopy starts a turn when a turn fails or a product reports an error (`harness.auto_debug`,
`products.problem_work`). The same agent may be fixing that fault already in another conversation, which
the new turn cannot see. This names those turns in its prompt, with the pull requests canopy saw them open.

Ids, times and pull request numbers ONLY: never a title, a branch, a path or a message, which can hold a
person's words. And only the agent's OWN work (its conversations, and the sessions it owns): another agent's
or a person's is not this agent's to know about. A sensitive conversation, one from a personal project, a
learning run and a review of someone's session are never named.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q

from apps.harness import initiator as who
from apps.harness import sensitivity
from apps.harness.models import Turn

from . import access, activity, session_state, staleness
from .models import RunnerBinding, Session

logger = logging.getLogger(__name__)

#: Turns named; the rest are counted.
SHOWN = 10
_ACTIONS = {"created": "opened", "merge": "merged or queued to merge"}


def prompt_lines(agent, repos, *, product: str = "") -> list[str]:
    """The prompt's section on `agent`'s work under way in `repos` (short names), and on its other running
    investigations (`product`'s, or failed turns' when there is none). Never raises: a prompt without it is
    still a prompt."""
    repos = sorted({str(r).rsplit("/", 1)[-1].lower() for r in repos or [] if r})
    try:
        with transaction.atomic():      # a database error here must not cost the caller its own transaction
            rows = _rows(agent, repos, product)
    except Exception:  # noqa: BLE001 — see above
        logger.exception("could not read what %s has under way", agent.slug)
        rows = []
    if not rows and not repos:
        return []
    lines = ["", "Before you write a fix, check that nobody is already making it: open pull requests and recent branches"
                 + (f" in {', '.join(repos)}" if repos else "") + " (canopy does not know which are still open)."]
    if rows:
        lines += ["Your own work running now that may touch this. If one of these is fixing the same fault, leave the "
                  "fix to it and say so when you finish the investigation:", *rows[:SHOWN]]
        if len(rows) > SHOWN:
            lines.append(f"- and {len(rows) - SHOWN} more")
    return lines


def _rows(agent, repos: list[str], product: str) -> list[str]:
    rows, named = [], set()
    for turn in _investigations(agent, product):
        named.add(turn.pk)
        ref = turn.origin_ref or {}
        ids = [str(i) for i in (ref.get("auto_debug"), *(ref.get("carries") or [])) if str(i).isdecimal()]
        rows.append(f"- turn {turn.pk}, since {_at(turn)}: investigation {', '.join(ids) or '-'}")
    for session in _sessions(agent, repos):
        turn = (staleness.driving_turns_of(session).exclude(status=Turn.QUEUED)
                .order_by("-claimed_at", "-created_at").first())
        if turn is None or turn.pk in named or _private(turn):
            continue
        named.add(turn.pk)
        prs = _pull_requests(session, repos)
        rows.append(f"- turn {turn.pk} in session {session.pk}, since {_at(turn)}"
                    + (f"; pull requests: {', '.join(prs)}" if prs else ""))
    return rows


def _at(turn) -> str:
    at = turn.started_at or turn.claimed_at or turn.created_at
    return at.isoformat(timespec="seconds")


def _private(turn) -> bool:
    from apps.harness import turn_access  # noqa: PLC0415 — it imports the session ACL lazily, and so do we

    return turn_access.on_personal_project(turn)


def _investigations(agent, product: str):
    from apps.harness import auto_debug  # noqa: PLC0415 — cycle: auto_debug -> this

    turns = Turn.objects.filter(agent=agent, status__in=session_state.IN_FLIGHT, initiator_kind=who.SYSTEM)
    turns = (turns.filter(initiator_via=auto_debug.PRODUCT_VIA, origin_ref__product=product) if product
             else turns.filter(initiator_via=auto_debug.VIA))
    return turns.order_by("-claimed_at")


def _sessions(agent, repos: list[str]) -> list[Session]:
    """The agent's own sessions running now that worked in one of `repos`, newest first. Starts from what is in
    flight, which is little, never from every session that ever touched a repo."""
    if not repos:
        return []
    ids: set = set(RunnerBinding.objects.filter(agent_status="working").values_list("session_id", flat=True))
    for pair in Turn.objects.filter(status__in=session_state.IN_FLIGHT).values_list("chat_session_id", "canopy_session_id"):
        ids.update(pk for pk in pair if pk)
    touches = Q()
    for repo in repos:
        touches |= activity.filter_q(repo=repo)
    found = (Session.objects.filter(pk__in=ids, content_deleted_at__isnull=True)
             .filter(Q(agent=agent) | Q(owner_agent=agent)).filter(touches)
             .exclude(status=Session.ARCHIVED).select_related("runner_binding", "runner_binding__runner")
             .order_by("-created_at"))
    return [s for s in found if session_state.is_running(s) and not sensitivity.is_sensitive(s)
            and not access.is_brain_conversation(s) and not access.is_review_conversation(s)]


def _pull_requests(session: Session, repos: list[str]) -> list[str]:
    """The pull requests canopy saw the session open or merge in `repos` (`Session.activity`), latest first."""
    out = []
    for pr in reversed((session.activity or {}).get("prs") or []):
        repo, number = str(pr.get("repo") or ""), pr.get("number")
        if repo.rsplit("/", 1)[-1] in repos and isinstance(number, int):
            did = ", ".join(_ACTIONS[a] for a in pr.get("actions") or [] if a in _ACTIONS)
            out.append(f"{repo}#{number}" + (f" ({did})" if did else ""))
    return out[:SHOWN]
