"""Fan-out receivers: turn the harness write path into live WS frames.

Mirrors apps/push/signals.py — a signal / post_save receiver schedules a
group_send on transaction.on_commit. Every publish is null-safe (see
groups.publish), so a realtime failure never breaks the write that triggered it.

Three sources, three frame types:
  - turn_events_appended (harness)       -> turn.{id}            "turn.event"
  - post_save Runner (harness)           -> supervisor.user.{id} "supervisor.runner"
  - post_save AgentWaitingSnapshot(push) -> supervisor.user.{id} "supervisor.waiting"

turn_events_appended is already sent post-commit (append_events fires it inside
its own on_commit), so its receiver publishes directly. The two post_save
receivers fire mid-transaction, so they defer their publish to on_commit.
"""
from __future__ import annotations

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from apps.harness import sensitivity
from apps.harness.models import Runner, Turn
from apps.harness.signals import sessions_reported, turn_events_appended
from apps.push.models import AgentWaitingSnapshot
from apps.workspaces.services import workspace_member_ids

from . import groups

# Ledger kinds that ALSO arrive on the session's transcript stream. Everything a
# runner tails out of the .jsonl — see stream_map.turn_event_to_frames for the
# aliases — as opposed to turn-lifecycle kinds (status / error / cancel), which
# no transcript ever contains.
TRANSCRIPT_ROW_KINDS = frozenset(
    {"user", "assistant", "tool_start", "tool_use", "tool_end", "tool_result"}
)


def _session_chat_events(turn, events):
    """The ledger events that still belong on the SESSION group.

    On a transcript-sourced session the chat rows are the transcript tailer's
    to ship: `/session-stream` sends every conversational record keyed by its
    durable composite ordinal, and the ledger's own copy of the same assistant
    text is a SECOND delivery under an id the client cannot reconcile with the
    first (the stored row's id from the tailer vs `<turn8>:<ledger seq>` here,
    because a transcript-sourced session never projects Messages from a Turn,
    so `_stored_identity_sync` falls back to a synthetic id).

    The other row kinds survive that on their own — tool rows reconcile on
    `tool_use_id` and user rows on their text — but an assistant row has no
    correlation key at all, so both copies render and every reply doubles on
    screen while a reload shows it once.

    Both runners ship `/session-stream` (the transcript is the durable source;
    runner/ec2 `_sync_session_streams` mirrors runner/canopy_runner
    `sync_session_streams`), which makes the ledger copy redundant rather than
    merely noisy.

    Ledger-sourced sessions (the dev stub, and pre-unification sessions that
    have not been reset) have no transcript to tail, so for them the ledger IS
    the only producer and every event goes through untouched.
    """
    # Function-local: keeps the chat app out of this module's import graph, as
    # the receiver below has always done.
    from apps.canopy_sessions.services import transcript_sourced

    session = turn.chat_session
    if session is None or not transcript_sourced(session):
        return events
    return [e for e in events if e.get("kind") not in TRANSCRIPT_ROW_KINDS]


@receiver(turn_events_appended, dispatch_uid="realtime_turn_events")
def _on_turn_events(sender, turn, rows, **kwargs):
    events = [groups.serialize_turn_event(row) for row in rows]
    group = groups.turn_group(turn.id)
    # A sensitive turn's log tail gets what the ledger stored, never the live words
    # (`TurnConsumer` refuses it as well): only its chat's own people hear those.
    tail = ([{**e, "payload": sensitivity.redact_payload(e.get("payload"))} for e in events]
            if kwargs.get("sensitive") else events)
    for event in tail:
        groups.publish(group, {"type": "turn.event", "event": event})
    # A session turn also fans out to the per-session multiplayer group (SP3), so
    # every participant on the session socket sees the streamed response.
    if turn.chat_session_id:
        sgroup = groups.session_group(turn.chat_session_id)
        turn_id = str(turn.id)
        for event in _session_chat_events(turn, events):
            groups.publish(sgroup, {"type": "chat.turn_event", "event": event, "turn_id": turn_id})


@receiver(post_save, sender=Turn, dispatch_uid="realtime_runnable_wake")
def _on_turn_enqueued(sender, instance: Turn, created, **kwargs):
    """A newly-QUEUED turn wakes runners in its tenant so a blocked/idle runner
    claims it now instead of waiting out its poll interval. Coarse per-workspace
    wake — it only PROMPTS a claim; claim_next_turn still gates everything. Deferred
    to on_commit (create fires mid-transaction) and null-safe like every publish."""
    if not created or instance.status != Turn.QUEUED:
        return
    slug = groups.turn_workspace_slug(instance)
    if not slug:
        return
    transaction.on_commit(
        lambda: groups.publish(groups.runnable_group(slug), {"type": "runner.wake"})
    )


#: The credential a cloud box copies into its gog keyring (`bootstrap_agents.sh
#: --credentials-only`): every gog call on the box reads that copy, not the vault.
GOOGLE_TOKEN_NAME = "gog-token"


@receiver(post_save, sender="agents.AgentCredential", dispatch_uid="realtime_credentials_changed")
def _on_agent_credential_saved(sender, instance, **kwargs):
    """A new `gog-token` (a reconnected Google mailbox, or one stored by hand) tells every
    online runner that may run the agent, cloud box or laptop, to copy it into gog now.
    A laptop used to hear nothing: its copy was a hand-made sign-in that, once expired,
    failed the agent's email turns there while the cloud boxes kept working. Without this a box
    kept the revoked token until its 30-minute credentials pass, and the agent's turns
    there failed on `invalid_grant` meanwhile. The timer stays as the backstop for a box
    that did not hear the frame. Every writer of a value ends in `update_or_create`, so
    this one receiver covers the browser sign-in, the vault import and a hand-stored
    token alike."""
    if instance.name != GOOGLE_TOKEN_NAME:
        return
    agent_id, slug = instance.agent_id, instance.agent.slug
    transaction.on_commit(lambda: _ring_credentials_changed(agent_id, slug))


def _ring_credentials_changed(agent_id, slug: str) -> None:
    from apps.agents.holding import runner_may_hold_agent  # noqa: PLC0415 — agents imports realtime
    from apps.agents.models import Agent  # noqa: PLC0415 — same cycle

    agent = Agent.objects.filter(pk=agent_id).first()
    if agent is None:
        return
    frame = {"type": "runner.credentials_changed", "agent": slug}
    # Every runner program: a cloud box runs its credentials pass, a laptop runner
    # `canopy agent bootstrap` (canopy_runner/cred_sync.py). A COMPUTER has no program.
    runners = Runner.objects.exclude(kind=Runner.COMPUTER).exclude(owner=None).select_related("owner")
    for runner in runners:
        if runner.live_status in (Runner.ONLINE, Runner.DEGRADED) and runner_may_hold_agent(runner, agent):
            groups.publish(groups.runner_group(runner.pk), frame)


@receiver(post_save, sender=Runner, dispatch_uid="realtime_runner")
def _on_runner_saved(sender, instance: Runner, **kwargs):
    # A runner with no owner has no user to notify (and no derivable tenant). A
    # computer's key holder is no fleet runner, and the supervisor never lists it.
    if not instance.owner_id or instance.kind == Runner.COMPUTER:
        return
    frame = {
        "type": "supervisor.runner",
        "runner": {
            "id": str(instance.id),
            "name": instance.name,
            "kind": instance.kind,
            "status": instance.live_status,
            "last_heartbeat_at": (
                instance.last_heartbeat_at.isoformat() if instance.last_heartbeat_at else None
            ),
        },
    }
    group = groups.supervisor_user_group(instance.owner_id)
    transaction.on_commit(lambda: groups.publish(group, frame))


@receiver(post_save, sender=AgentWaitingSnapshot, dispatch_uid="realtime_waiting")
def _on_waiting_saved(sender, instance: AgentWaitingSnapshot, **kwargs):
    agent = instance.agent
    if not agent.workspace_id:
        return
    frame = {
        "type": "supervisor.waiting",
        "agent": agent.slug,
        "waiting_count": instance.waiting_count,
    }
    member_ids = workspace_member_ids(agent.workspace)

    def _fire():
        for uid in member_ids:
            groups.publish(groups.supervisor_user_group(uid), frame)

    transaction.on_commit(_fire)


@receiver(sessions_reported, dispatch_uid="realtime_sessions_reported")
def _on_sessions_reported(sender, runner, **kwargs):
    """A runner reported a change to its open sessions -> ring the owner's supervisor
    group. The frame is a doorbell, not the list: the one client that reads it (/ide,
    `useIdeData.frameChange`) only asks whether something changed and then refetches
    its own list, throttled. So it names the runner and when, and no list is built:
    building every visible session on every report, for every box, every ~10s, was
    the report's main cost. Already post-commit (the sender fires inside its own
    on_commit), so publish directly."""
    # A report identical to the last (`changed=False`) changes nothing a viewer sees.
    if not runner.owner_id or not kwargs.get("changed", True):
        return
    frame = {
        "type": "supervisor.sessions",
        "runner": str(runner.pk),
        "changed_at": timezone.now().isoformat(),
    }
    groups.publish(groups.supervisor_user_group(runner.owner_id), frame)
