"""THE way anything records an analytics fact: `emit`.

One writer for `Activity`, so every producer stamps the same who / where / what /
when and analytics is one indexed read (`apps/events/analytics.py`). A producer
never builds an `Activity` row itself (`apps/workspaces/tests/test_workspace_health_and_analytics.py::test_activity_has_one_writer`).

Recording a fact must never be able to undo the action it describes: `emit` runs
in its own savepoint and swallows its own failure (logged), so a bad fact cannot
poison the caller's transaction. Turn facts go through `for_turn`, which derives
tenancy, agent and person from the turn exactly once.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.workspaces import testpeople

from .models import Activity

logger = logging.getLogger(__name__)

#: The vocabulary. A new kind is added here first, so a reader of the table can
#: see every kind that exists without grepping producers.
TURN_ENQUEUED = "turn.enqueued"
TURN_FINISHED = "turn.finished"
CHAT_SESSION_CREATED = "chat.session.created"
CHAT_MESSAGE = "chat.message"
SETTING_CHANGED = "setting.changed"
MCP_CALL = "mcp.call"
#: A new cloud box's pairing invitation: made, approved, and used to pair
#: (`apps/harness/api_runner_invitations.py`).
RUNNER_INVITED = "runner.invited"
RUNNER_INVITATION_APPROVED = "runner.invitation.approved"
RUNNER_PAIRED = "runner.paired"
#: A laptop box's browser pairing approved by a person
#: (`apps/harness/api_runner_pairings.py`); `runner.paired` follows when it claims.
RUNNER_PAIRING_APPROVED = "runner.pairing.approved"
#: A cloud runner's device key was replaced by its box re-pairing (a replaced
#: instance, or a box adopted into running several runners).
RUNNER_REKEYED = "runner.rekeyed"
#: canopy-web changed a runner fleet's size (`apps/harness/fleets.py`): `from` and
#: `to` are the group's desired capacity, so the series is how many members ran.
RUNNER_FLEET_SCALED = "runner.fleet.scaled"
#: A used machine of a runner fleet was emptied and deleted
#: (`apps/harness/fleet_replacements.py`): why, what took over, and how many of its
#: sessions moved, closed, were stopped, or were ever refused.
RUNNER_FLEET_REPLACED = "runner.fleet.replaced"
#: A workspace tree left a runner fleet (`fleets.retire_tree`): withdrawn by a person,
#: or by canopy-web when its owner or the fleet's lost their right to it. In the TREE's
#: workspace; `retired` is how many of its runners went.
RUNNER_FLEET_TREE_RETIRED = "runner.fleet.tree_retired"
#: An admin of an organisation approved a runner fleet for its vaults, or an approval was
#: withdrawn (`apps/harness/fleet_charters.py`). In the organisation's root workspace.
RUNNER_FLEET_CHARTERED = "runner.fleet.chartered"
RUNNER_FLEET_CHARTER_WITHDRAWN = "runner.fleet.charter_withdrawn"
#: What a coach did, from its own login inside its running turn
#: (`apps/canopy_sessions/api_coaching.py`): a note went out, how the person replied, and a
#: friction pattern was recorded. Ids and closed words only; `finding_routed` names no person.
COACHING_NOTE_SENT = "coaching.note_sent"
COACHING_REPLY = "coaching.reply"
COACHING_FINDING_ROUTED = "coaching.finding_routed"
#: A board task's status became done (`agents.work.record_changes`, the one place a task's history is
#: written): `agent` is its assignee agent, `actor` who closed it. `ref` is the history row, so a task
#: done, reopened and done again counts twice — two pieces of finished work.
TASK_DONE = "task.done"
#: A Brain learner raised a new finding (`brain.emit`; a repeat that folds into an open one is not new),
#: and a person or admin agent first decided one: open -> accepted, dismissed or done (`brain.findings.set_status`).
#: `meta` holds the learner, its purpose class and the finding's type word, never its words.
BRAIN_FINDING_RAISED = "brain.finding.raised"
BRAIN_FINDING_DECIDED = "brain.finding.decided"
#: More of Brain's own record, for measuring whether it works (`apps/brain/facts.py` writes every brain fact): a
#: finding becoming done (what a fix's holding is measured from), the shadow auto-decider proposing a decision, a
#: prediction marked held or not, and a learning run ending with how much it read and whose words were in it.
BRAIN_FINDING_DONE = "brain.finding.done"
BRAIN_FINDING_SHADOWED = "brain.finding.shadowed"
BRAIN_PREDICTION_CHECKED = "brain.prediction.checked"
BRAIN_RUN_FINISHED = "brain.run.finished"
#: An agent labelled a randomly drawn finding or session (`apps/brain/audits.py`): what Brain's unbiased precision,
#: recall, incidence and calibration are estimated from.
BRAIN_AUDIT_LABELLED = "brain.audit.labelled"
#: References to what fixed a finding were added after it was done (`apps/brain/evidence.py`): a fix found later.
BRAIN_FINDING_EVIDENCED = "brain.finding.evidenced"
#: A finding done was set back to open or accepted (`apps/brain/findings.py`): the people saying the fix did not do it.
BRAIN_FINDING_REOPENED = "brain.finding.reopened"
#: A person viewed pages of canopy's web app (`apps/products/api.py::record_page_views`, batched by the browser):
#: `meta.route` is the page's route PATTERN (`/w/:workspace/brain`, one of the SPA's pages), never the URL, an id or a
#: query; `meta.n` how many views the batch held. What canopy's own product areas count their views from.
PAGE_VIEW = "page.view"
KINDS = (TURN_ENQUEUED, TURN_FINISHED, CHAT_SESSION_CREATED, CHAT_MESSAGE, SETTING_CHANGED, MCP_CALL,
         RUNNER_INVITED, RUNNER_INVITATION_APPROVED, RUNNER_PAIRED, RUNNER_PAIRING_APPROVED, RUNNER_REKEYED,
         RUNNER_FLEET_SCALED, RUNNER_FLEET_REPLACED, RUNNER_FLEET_TREE_RETIRED, RUNNER_FLEET_CHARTERED,
         RUNNER_FLEET_CHARTER_WITHDRAWN,
         COACHING_NOTE_SENT, COACHING_REPLY, COACHING_FINDING_ROUTED,
         TASK_DONE, BRAIN_FINDING_RAISED, BRAIN_FINDING_DECIDED, BRAIN_FINDING_DONE, BRAIN_FINDING_SHADOWED,
         BRAIN_PREDICTION_CHECKED, BRAIN_RUN_FINISHED, BRAIN_AUDIT_LABELLED, BRAIN_FINDING_EVIDENCED,
         BRAIN_FINDING_REOPENED, PAGE_VIEW)


def _actor_kind(actor, agent=None) -> str:
    """Who `actor` is: an agent's own canopy login is the agent — Ada sending Hal work
    is not a person, whichever agent the fact is about. That is `Agent.user`, or the
    account at the agent's own address when nobody linked the two (never its owner's
    address; `Agent.email` is free text, so this decides a count and no access). No actor,
    or a connected system's account (`ANALYTICS_SERVICE_ACCOUNTS`), is the system.
    Everyone else is a person."""
    from apps.agents.models import Agent

    if actor is None:
        return Activity.SYSTEM
    if agent is not None and agent.is_own_login(actor):
        return Activity.AGENT
    email = (actor.email or "").lower()
    if email and email in {a.lower() for a in settings.ANALYTICS_SERVICE_ACCOUNTS}:
        return Activity.SYSTEM
    is_agent = Q(user_id=actor.pk)
    if email:
        is_agent |= Q(email__iexact=email) & (Q(owner=None) | ~Q(owner_id=actor.pk))
    return Activity.AGENT if Agent.objects.filter(is_agent).exists() else Activity.USER


def reclassify() -> int:
    """Re-apply `_actor_kind` to facts already recorded as a person — for facts
    written before an actor was known not to be one. Returns how many
    changed."""
    people = Activity.objects.filter(actor_kind=Activity.USER)
    changed = 0
    for actor in get_user_model().objects.filter(pk__in=people.values("actor")):
        kind = _actor_kind(actor)
        if kind != Activity.USER:
            changed += people.filter(actor=actor).update(actor_kind=kind)
    return changed


def repo_of(*, turn=None, session=None) -> str:
    """The repository a fact is about when it is not an agent's work: a repo turn's
    `project`, or the `project` of a session no agent runs (a person's own Claude
    Code session in a repo). Blank for agent work — an agent's chat keeps its
    worktree in `Session.emdash_project`, and its agent is the dimension. THE one
    rule, for facts and token usage alike."""
    if turn is not None:
        if turn.agent_id:
            return ""
        if turn.chat_session_id:
            session = turn.chat_session
        else:
            return turn.project or ""
    if session is not None and not session.agent_id:
        return session.project or ""
    return ""


def emit(kind: str, *, workspace, actor=None, actor_kind: str = "", agent=None,
         surface: str = "", ref: str = "", meta: dict | None = None, at=None,
         dedupe: bool = False, project: str = "") -> Activity | None:
    """Record one fact. `workspace` is a Workspace or its slug and is required —
    a fact with no tenant is dropped (logged), never stored as visible-to-all.

    `dedupe=True` skips the write when a fact of this kind already names `ref`;
    the backfill uses it so a re-run never double-counts."""
    if kind not in KINDS:
        raise ValueError(f"unknown activity kind {kind!r}; add it to activity.KINDS")
    slug = getattr(workspace, "slug", workspace)
    if not slug:
        logger.warning("activity %s dropped: no workspace (ref=%s)", kind, ref)
        return None
    actor = actor if getattr(actor, "is_authenticated", False) else None
    if actor is not None and testpeople.is_test(actor):
        return None  # a test person is out of analytics (apps/workspaces/testpeople.py)
    try:
        with transaction.atomic():
            if dedupe and ref and Activity.objects.filter(kind=kind, ref=ref).exists():
                return None
            return Activity.objects.create(
                workspace_id=slug, kind=kind, at=at or timezone.now(),
                actor=actor, actor_kind=actor_kind or _actor_kind(actor, agent),
                agent=agent, agent_slug=agent.slug if agent is not None else "",
                project=project[:100], surface=surface[:32], ref=str(ref)[:64], meta=meta or {},
            )
    except Exception:  # noqa: BLE001 — a fact is never worth a failed action
        logger.exception("could not record activity %s (ref=%s)", kind, ref)
        return None


#: Turn origin -> the surface it arrived through, in the words the dashboard shows.
_ORIGIN_SURFACE = {
    "canopy_web_chat": "chat", "canopy_scheduler": "scheduler", "email": "email",
    "slack": "slack", "ace_web": "ace-web", "api": "api", "site_message": "site",
}


def turn_actor(turn):
    """The person a turn is for: who asked (`initiator_user`), else who enqueued it."""
    return turn.initiator_user if turn.initiator_user_id else (
        turn.enqueued_by if turn.enqueued_by_id else None)


#: How a person's own session ended when it closed without saying so (a shut laptop lid): the ordinary sweep marks
#: the turn `lost`, but no machine of canopy's lost any work, so its fact is not a failure.
ENDED = "ended"


def outcome_of(turn) -> str:
    """The status a turn's fact carries: the turn's own, except a direct turn (`Turn.ORIGIN_LOCAL`) whose lease
    lapsed, which is `ENDED`."""
    return ENDED if turn.origin == turn.ORIGIN_LOCAL and turn.status == turn.LOST else turn.status


def for_turn(kind: str, turn, *, at=None, dedupe: bool = False, **meta) -> Activity | None:
    """A turn fact: tenancy from `Turn.tenant_slug`, agent from `acting_agent`,
    person from `turn_actor`, surface from the origin, and — once a box has it —
    the runner it ran on (`runner`, `runner_kind`), kept by name so the fact
    still says where after the box is retired."""
    agent = turn.acting_agent
    actor = turn_actor(turn)
    # A turn a TRIGGER fired (a schedule, alarm mail) is canopy's, though it names
    # the person accountable for it (apps/harness/triggers.py).
    kind_of_actor = (Activity.SYSTEM if turn.initiator_kind == "system"
                     else Activity.CONTACT if turn.initiator_contact_id and actor is None
                     else Activity.AGENT if turn.initiator_agent and actor is None
                     else _actor_kind(actor, agent))
    return emit(kind, workspace=turn.tenant_slug, actor=actor, actor_kind=kind_of_actor,
                agent=agent, surface=_ORIGIN_SURFACE.get(turn.origin, turn.origin),
                ref=f"{turn.pk}", at=at, dedupe=dedupe, project=repo_of(turn=turn),
                meta={"status": outcome_of(turn), "origin": turn.origin, **runner_of(turn),
                      **who_and_where(turn, actor if kind_of_actor == Activity.AGENT else None), **meta})


def thread_of(turn) -> str:
    """The conversation a turn belongs to, as `session:<uuid>` (a chat, which is
    also where a bound Slack thread lives) or `mail:<uuid>` (an email thread), or
    "" for a turn that is not part of one (a schedule, a bare API dispatch)."""
    if turn.chat_session_id:
        return f"session:{turn.chat_session_id}"
    thread_id = (turn.origin_ref or {}).get("thread_id") if isinstance(turn.origin_ref, dict) else None
    if turn.origin == "email" and thread_id:
        return f"mail:{thread_id}"
    return ""


def who_and_where(turn, agent_login=None) -> dict:
    """The ids the network view (`analytics.network`) joins on, none of them
    content: the thread, the contact who asked, and the agent that asked —
    `initiator_agent`, else the agent whose own login the actor is."""
    out = {}
    if thread := thread_of(turn):
        out["thread"] = thread
    if turn.initiator_contact_id:
        out["contact"] = turn.initiator_contact_id
    by_agent = turn.initiator_agent
    if not by_agent and agent_login is not None:
        identity = getattr(agent_login, "agent_identity", None)
        by_agent = identity.slug if identity is not None else ""
    if by_agent:
        out["by_agent"] = by_agent
    return out


def runner_of(turn) -> dict:
    """{runner, runner_kind} of the box that claimed `turn`, or {} when none has."""
    box = turn.claimed_by if turn.claimed_by_id else None
    return {"runner": box.name, "runner_kind": box.kind} if box is not None else {}
