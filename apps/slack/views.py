"""Slack's two webhooks: the Events API and the ``/canopy`` slash command.

Bare Django views, not Ninja: the body must be read RAW to check its signature,
and Slack's request/response shapes are its own. Allowlisted as ``/api/slack/``
in ``apps/common/middleware.py`` and self-enforcing via the signing secret, the
same arrangement as ``/api/inbound/``.

Response rules that look odd and are deliberate:

* **Anything verified gets a 200**, including a message we refuse. A non-2xx
  makes Slack redeliver, so a refusal on the wire becomes a retry storm; the
  refusal goes back to the human as an ephemeral message instead.
* **Unconfigured is 503**, not 401 — the deployment is not set up, which is a
  different fact from "your signature is wrong", and should read as one.
"""
from __future__ import annotations

import json
import logging

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.events import services as events_services
from apps.events.models import Event
from apps.harness import clis
from apps.workspaces.models import Workspace

from . import approvals as approval_cards
from . import choices, client, ingest, relay, services
from .verify import SignatureError, verify_slack_signature

logger = logging.getLogger(__name__)


def _verified(request: HttpRequest) -> HttpResponse | None:
    """None when the request is Slack's; otherwise the response to send."""
    if not services.is_configured():
        return HttpResponse("Slack is not configured on this deployment.", status=503)
    try:
        verify_slack_signature(
            secret=services.signing_secret(),
            body=request.body,
            timestamp=request.headers.get("X-Slack-Request-Timestamp", ""),
            signature=request.headers.get("X-Slack-Signature", ""),
        )
    except SignatureError as e:
        logger.warning("slack signature rejected: %s", e)
        return HttpResponse(status=401)
    return None


def _tell(installation, inbound: services.Inbound, text: str) -> None:
    """Say something only the sender sees, where they will see it.

    Threaded ONLY when they wrote inside a thread. For a top-level message,
    threading under that message is invisible: an ephemeral reply leaves no
    "1 reply" marker, so the note exists only for someone who opens a thread
    they have no reason to open. That is how a first mention gets its
    "link your account" reply and looks like silence.
    """
    if installation is None:
        return
    try:
        client.post_ephemeral(installation.bot_token, channel=inbound.channel_id,
                              user=inbound.slack_user_id, text=text,
                              thread_ts=inbound.thread_ts)
    except Exception as e:  # noqa: BLE001 — a failed courtesy note must not fail the event
        logger.exception("could not post a Slack ephemeral reply")
        _record(installation, inbound, "reply_failed", str(e), level=Event.ERROR)


def _tell_unlinked(installation, inbound: services.Inbound, outcome: services.Outcome) -> None:
    """Once per person: why agents treat them as an outside contact, and how to end it."""
    if note := services.unlinked_note(outcome.turn):
        _tell(installation, inbound, note)


def _record(installation, inbound: services.Inbound, status: str, summary: str,
            level: str = "", outcome: services.Outcome | None = None) -> None:
    """Every message canopy did NOT turn into a turn leaves a row in the fleet log.

    The access log only says `POST /api/slack/events 200` whatever happened, so
    "I mentioned it and nothing happened" was answerable only by elimination.
    Coalesced per (status, sender, channel): a user retrying while unlinked
    bumps one row's count instead of writing one per attempt.
    """
    if installation is None:
        return
    # The tenant the message was about, else the Slack's home tenant: a Slack
    # can serve several, and a refusal that resolved to none still needs a row.
    workspace_id = services.log_workspace(installation, outcome)
    if workspace_id is None:
        return
    try:
        events_services.record([{
            "source": "slack",
            "kind": f"slack.{status}",
            "level": level or Event.WARN,
            "key": f"{status}:{inbound.slack_user_id}:{inbound.channel_id}",
            "summary": summary[:500],
            "payload": {"team": inbound.team_id, "channel": inbound.channel_id,
                        "user": inbound.slack_user_id, "ts": inbound.ts},
        }], workspace=Workspace.objects.get(pk=workspace_id))
    except Exception:  # noqa: BLE001 — bookkeeping must not fail the event
        logger.exception("could not record a Slack event")


def _edit_from_event(body: dict) -> services.Inbound | None:
    """An edited channel message, as the message it now is — or None.

    Edits are otherwise ignored (see `_inbound_from_event`). This only reads
    one; whether it is acted on is `_retry_refused_edit`'s call.
    """
    event = body.get("event") or {}
    if event.get("type") != "message" or event.get("subtype") != "message_changed" \
            or event.get("channel_type") not in ("channel", "group"):
        return None
    message = event.get("message") or {}
    if message.get("bot_id"):
        return None
    return services.Inbound(
        team_id=str(body.get("team_id") or event.get("team") or ""),
        channel_id=str(event.get("channel") or ""),
        slack_user_id=str(message.get("user") or ""),
        text=str(message.get("text") or ""),
        ts=str(message.get("ts") or ""),
        thread_ts=str(message.get("thread_ts") or ""),
    )


def _retry_refused_edit(installation, edit: services.Inbound) -> bool:
    """Should this edit be handled as a fresh mention? Once, and only to fix a no-agent refusal.

    `@canopy what's my email?` with several agents on is refused for naming
    none, and the obvious fix is to edit `hal` in. Slack sends that as
    `message_changed`, and an unhandled edit would leave the corrected ask
    going nowhere while looking sent. Only an edit of the
    exact message canopy refused, still mentioning the bot, is retried — and the
    refusal is consumed atomically, so a second edit of a message that did go
    through can never ask the agent twice. A retry refused again re-records the
    refusal, so the next edit gets its own try.
    """
    if not edit.ts or f"<@{installation.bot_user_id}>" not in edit.text:
        return False
    return bool(Event.objects.filter(
        source="slack", kind=f"slack.{services.NO_AGENT}",
        key=f"{services.NO_AGENT}:{edit.slack_user_id}:{edit.channel_id}",
        payload__team=edit.team_id, payload__ts=edit.ts,
    ).update(kind=f"slack.{services.NO_AGENT}.retried"))


def _inbound_from_event(body: dict) -> services.Inbound | None:
    event = body.get("event") or {}
    kind = event.get("type")
    # Never react to a bot — including ourselves, whose own replies arrive as
    # `message.im` events in a DM. `subtype` covers edits, joins, deletions —
    # except `file_share`, which is simply a person's message with a file on it.
    # Dropping that one silently lost every reply that carried a screenshot.
    if event.get("bot_id") or event.get("subtype") not in (None, "file_share"):
        return None
    follow = False
    if kind == "app_mention":
        is_dm = False
    elif kind == "message" and event.get("channel_type") == "im":
        is_dm = True
    elif kind == "message" and event.get("channel_type") in ("channel", "group") \
            and event.get("thread_ts"):
        # A plain reply in a channel thread. Slack sends EVERY message in every
        # channel the bot is in once `message.channels` is subscribed; only
        # replies in a thread canopy is already part of go any further, and
        # that check (`events`) happens before anything is recorded.
        is_dm, follow = False, True
    else:
        return None
    return services.Inbound(
        team_id=str(body.get("team_id") or event.get("team") or ""),
        channel_id=str(event.get("channel") or ""),
        slack_user_id=str(event.get("user") or ""),
        text=str(event.get("text") or ""),
        ts=str(event.get("ts") or ""),
        thread_ts=str(event.get("thread_ts") or ""),
        is_dm=is_dm,
        follow=follow,
        files=tuple(f for f in (event.get("files") or []) if isinstance(f, dict)),
    )


@csrf_exempt
@require_POST
def events(request: HttpRequest) -> HttpResponse:
    refused = _verified(request)
    if refused is not None:
        return refused
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return HttpResponse(status=400)
    if body.get("type") == "url_verification":
        return JsonResponse({"challenge": body.get("challenge", "")})
    if body.get("type") != "event_callback":
        return JsonResponse({"ok": True})
    if str((body.get("event") or {}).get("type") or "") == "agent_session_stopped":
        return _stop_from_slack(body)
    edit = _edit_from_event(body)
    inbound = edit or _inbound_from_event(body)
    if inbound is None or not inbound.slack_user_id:
        return JsonResponse({"ok": True})
    installation = services.installation_for(inbound.team_id)
    if installation is None:
        # Nothing to reply with (no bot token) and no tenant to log against.
        logger.warning("slack event for a team with no installation: %s", inbound.team_id)
        return JsonResponse({"ok": True})
    if edit is not None and not _retry_refused_edit(installation, edit):
        return JsonResponse({"ok": True})
    if inbound.follow:
        # A reply that mentions the bot also arrives as `app_mention`, which
        # handles it; and a thread canopy is not in is none of canopy's business.
        # Dropped here, unread and unrecorded.
        if f"<@{installation.bot_user_id}>" in inbound.text or \
                not services.has_thread_session(installation, inbound):
            return JsonResponse({"ok": True})
    try:
        outcome = services.handle_message(inbound)
    except Exception as e:  # noqa: BLE001
        logger.exception("slack event failed")
        _record(installation, inbound, "failed", repr(e), level=Event.ERROR)
        _tell(installation, inbound, "Something went wrong handing that to canopy. It has been logged.")
        return JsonResponse({"ok": True})
    if outcome.status not in services.OK_STATUSES:
        _record(installation, inbound, outcome.status, outcome.message or outcome.extra.get("log", ""),
                outcome=outcome)
        # No message: the answer was said publicly in the thread (a closed
        # conversation's notice), so there is nothing private to add.
        if outcome.message:
            _tell(installation, inbound, outcome.message)
    elif outcome.status in (services.ANSWERED, services.MOVED, services.NOTHING_QUEUED, services.READING_CHANNEL):
        _tell(installation, inbound, outcome.message)
    # A SENT message is acknowledged by its public status line in the thread
    # (apps/slack/status.py) — picked up, or blocked and why — so no private note.
    _tell_unlinked(installation, inbound, outcome)
    return JsonResponse({"ok": True})


def _ephemeral(text: str) -> JsonResponse:
    return JsonResponse({"response_type": "ephemeral", "text": text})


@csrf_exempt
@require_POST
def commands(request: HttpRequest) -> HttpResponse:
    """``/canopy <agent> <ask>`` · ``/<agent> <ask>`` · ``/canopy link`` · ``/canopy agents``.

    A slash command has no message of its own to thread under, so the bot posts
    one — "<user> asked <agent>: …" — and the conversation lives in that
    message's thread, exactly as if it had started with a mention.

    Every command is registered in the Slack APP's config, not here, and Slack
    shows every one to everyone in the workspace. So `/hal` is just a command
    whose name is an agent's slug: whether hal answers is decided here, per
    request, by the same switch and the same member/contact rule as a mention.
    """
    refused = _verified(request)
    if refused is not None:
        return refused
    post = request.POST
    team_id, channel_id = post.get("team_id", ""), post.get("channel_id", "")
    slack_user_id, text = post.get("user_id", ""), (post.get("text") or "").strip()
    installation = services.installation_for(team_id)
    if installation is None:
        return _ephemeral("This Slack workspace isn't connected to canopy.")
    command = str(post.get("command") or "").lstrip("/").lower()
    if command and command != "canopy":
        # `/hal what's on today?` is `/canopy hal what's on today?`.
        text = f"{command} {text}".strip()
    word = text.split(" ", 1)[0].lower()
    if word == "link":
        return _ephemeral(f"Link your canopy account: {services.link_url(team_id, slack_user_id)}")
    if word in ("", "help", "agents"):
        return _ephemeral(services.agent_list(installation)
                          + " Add `--history` before your ask to give the agent this channel's recent"
                          " messages: `/canopy hal --history --min 30 pick this up`, `--history --msgs 5`,"
                          " `--history --threads 3` or `--history 9am` (your Slack timezone)."
                          " Or paste a link to a thread in your ask, and the agent gets that thread."
                          " `/hal read-channel <ask>` reads everything in this channel since hal's last read"
                          " (a channel a workspace admin allow-listed for it)."
                          " `/canopy cloud` sends anything of yours stuck behind an offline"
                          " runner to a cloud runner (runner admins only).")
    if word == services.CLOUD_WORD:
        return _ephemeral(services.route_mine_to_cloud(installation, slack_user_id).message)

    agents = {a.slug.lower(): a for a in services.enabled_agents(installation)}
    agent = agents.get(word.rstrip(":,"))
    if agent is None:
        return _ephemeral(services.agent_list(installation))
    # Checked before the anchor is posted, against the AGENT's tenant: a
    # blocked sender must not get a public "asked hal" line for nothing.
    _principal, refusal = services.resolve_principal(installation, slack_user_id, agent.workspace_id, agent=agent)
    if refusal is not None:
        return _ephemeral(refusal.message)
    ask = text.split(" ", 1)[1].strip() if " " in text else ""
    if not ask:
        usage = f"/{agent.slug}" if command == agent.slug else f"/canopy {agent.slug}"
        return _ephemeral(f"What would you like `{agent.slug}` to do? `{usage} <ask>` — or"
                          f" `{usage} --history --min 30 <ask>` to include the channel's last 30 minutes"
                          " (or `--history --msgs 5` for its last 5 messages, `--history --threads 3` for"
                          " its 3 most recently active threads, or `--history 9am` for everything since 9"
                          " on your clock), or paste a link to a thread. Start it with `--codex` or `--claude`"
                          " to choose the agent CLI the thread runs on.")
    # A slash command always starts a new thread, so only the agent can refuse its
    # CLI — asked before the public anchor, which would otherwise announce an ask
    # that never runs.
    cli, rest = services.cli_flag(ask)
    if cli and (refused := clis.refusal(agent, cli)) is not None:
        return _ephemeral(f"{refused}. Nothing you wrote here was sent.")
    on = f" on {clis.label(cli)}" if cli else ""
    anchor = f"<@{slack_user_id}> asked *{agent.slug}*{on}: {rest}"
    try:
        root_ts = client.post_message(installation.bot_token, channel=channel_id, text=anchor)
    except client.SlackApiError as e:
        if e.error in ("not_in_channel", "channel_not_found"):
            return _ephemeral("I'm not in this channel. Invite me with `/invite @canopy`, then try again.")
        logger.exception("slack slash command could not post its anchor")
        return _ephemeral(f"Slack refused the post ({e.error}).")
    # The anchor BECOMES the status line: one message that says what was asked
    # and what is happening to it, rather than two saying half each.
    inbound = services.Inbound(team_id=team_id, channel_id=channel_id, slack_user_id=slack_user_id,
                               text=f"{agent.slug} {ask}", ts=root_ts, thread_ts=root_ts,
                               adopt_ts=root_ts, adopt_prefix=anchor,
                               # A slash command is the one payload that names the channel
                               # (events carry only its id) — kept for the caller envelope.
                               channel_name=str(post.get("channel_name") or ""))
    outcome = services.handle_message(inbound)
    _tell_unlinked(installation, inbound, outcome)
    return _ephemeral(outcome.message)


@csrf_exempt
@require_POST
def interactions(request: HttpRequest) -> HttpResponse:
    """Button presses on canopy's posts (Block Kit `block_actions`): a question
    post, a status line's Run-on-cloud, a closed conversation's Start-a-new-session,
    a reply button on a post in a bound thread.

    Signed exactly like the other two webhooks. Only OUR buttons are acted on: a
    checkbox or radio toggle also arrives here, one payload per click, and is
    just a change of selection that the eventual Submit carries in `state`.
    """
    from . import menus, status

    refused = _verified(request)
    if refused is not None:
        return refused
    try:
        payload = json.loads(request.POST.get("payload") or "{}")
    except ValueError:
        return HttpResponse(status=400)
    if payload.get("type") != "block_actions":
        return HttpResponse(status=200)
    action = (payload.get("actions") or [{}])[0]
    action_id = str(action.get("action_id") or "")
    if action_id in ingest.ACTIONS:
        return _ingest_click(payload, action_id, action)
    from apps.huddles import checkins

    if action_id in checkins.ACTIONS:
        return _group_run_click(payload, action_id, action)
    if action_id in approval_cards.ACTIONS:
        return approval_cards.handle_click(payload, action)
    if not (action_id.startswith((menus.PICK, choices.ACTION_PREFIX))
            or action_id in (menus.SUBMIT, menus.DISMISS, status.ROUTE_CLOUD, services.RESTART_CLOSED)):
        return HttpResponse(status=200)
    installation = services.installation_for(str((payload.get("team") or {}).get("id") or ""))
    if installation is None:
        return HttpResponse(status=200)
    message = payload.get("message") or {}
    container = payload.get("container") or {}
    inbound = services.Inbound(
        team_id=installation.team_id,
        channel_id=str((payload.get("channel") or {}).get("id") or container.get("channel_id") or ""),
        slack_user_id=str((payload.get("user") or {}).get("id") or ""),
        text="", ts=str(container.get("message_ts") or message.get("ts") or ""),
        thread_ts=str(message.get("thread_ts") or ""),
    )
    try:
        if action_id.startswith(choices.ACTION_PREFIX):
            outcome = choices.click(installation, inbound, action, message)
        elif action_id == services.RESTART_CLOSED:
            outcome = services.restart_from_click(
                installation, slack_user_id=inbound.slack_user_id, channel_id=inbound.channel_id,
                message_ts=inbound.ts, action=action,
            )
        elif action_id == status.ROUTE_CLOUD:
            outcome = services.route_from_click(
                installation, slack_user_id=inbound.slack_user_id, channel_id=inbound.channel_id,
                action=action,
            )
        else:
            outcome = services.answer_from_click(
                installation, slack_user_id=inbound.slack_user_id, channel_id=inbound.channel_id,
                message_ts=inbound.ts, action=action, state=payload.get("state") or {},
            )
    except Exception as e:  # noqa: BLE001
        logger.exception("slack interaction failed")
        _record(installation, inbound, "failed", repr(e), level=Event.ERROR)
        return HttpResponse(status=200)
    if outcome.status not in services.OK_STATUSES:
        _record(installation, inbound, outcome.status, outcome.message, outcome=outcome)
        _tell(installation, inbound, outcome.message)
    elif outcome.status in (services.STALE, services.MOVED):
        _tell(installation, inbound, outcome.message)
    return HttpResponse(status=200)


def _ingest_click(payload: dict, action_id: str, action: dict) -> HttpResponse:
    """Approve / Decline / Revoke on a channel-ingest post (apps/slack/ingest.py).

    The decision is only ever taken from the post canopy made for that ingest,
    in that channel: the button's value names the ingest, and `ingest` checks it
    against the channel and message the click came from."""
    installation = services.installation_for(str((payload.get("team") or {}).get("id") or ""))
    if installation is None:
        return HttpResponse(status=200)
    container = payload.get("container") or {}
    inbound = services.Inbound(
        team_id=installation.team_id,
        channel_id=str((payload.get("channel") or {}).get("id") or container.get("channel_id") or ""),
        slack_user_id=str((payload.get("user") or {}).get("id") or ""),
        text="", ts=str(container.get("message_ts") or (payload.get("message") or {}).get("ts") or ""),
    )
    args = {"ingest_id": str(action.get("value") or ""), "slack_user_id": inbound.slack_user_id,
            "channel_id": inbound.channel_id, "message_ts": inbound.ts}
    try:
        if action_id == ingest.REVOKE:
            note = ingest.revoke_from_click(installation, **args)
        else:
            note = ingest.decide(installation, approve=action_id == ingest.APPROVE, **args)
    except Exception as e:  # noqa: BLE001
        logger.exception("slack ingest click failed")
        _record(installation, inbound, "failed", repr(e), level=Event.ERROR)
        note = "Something went wrong recording that. It has been logged; nothing was read."
    if note:
        _tell(installation, inbound, note)
    return HttpResponse(status=200)


def _group_run_click(payload: dict, action_id: str, action: dict) -> HttpResponse:
    """Confirm / Skip on a project check-in's announcement (apps/huddles/checkins.py).

    Only the lead's click counts, and only on the post canopy made for that run
    in that channel. Confirm is the one thing that reads a check-in's channel."""
    from apps.huddles import checkins

    installation = services.installation_for(str((payload.get("team") or {}).get("id") or ""))
    if installation is None:
        return HttpResponse(status=200)
    container = payload.get("container") or {}
    inbound = services.Inbound(
        team_id=installation.team_id,
        channel_id=str((payload.get("channel") or {}).get("id") or container.get("channel_id") or ""),
        slack_user_id=str((payload.get("user") or {}).get("id") or ""),
        text="", ts=str(container.get("message_ts") or (payload.get("message") or {}).get("ts") or ""),
    )
    try:
        note = checkins.click(installation, run_id=str(action.get("value") or ""),
                              slack_user_id=inbound.slack_user_id, channel_id=inbound.channel_id,
                              message_ts=inbound.ts, confirm=action_id == checkins.CONFIRM)
    except Exception as e:  # noqa: BLE001
        logger.exception("check-in click failed")
        _record(installation, inbound, "failed", repr(e), level=Event.ERROR)
        note = "Something went wrong recording that. It has been logged; nothing was read."
    if note:
        _tell(installation, inbound, note)
    return HttpResponse(status=200)


def _stopper_name(installation, slack_user_id: str) -> str:
    """Who pressed Stop: their canopy name if linked, else their Slack name, else ""."""
    if not slack_user_id:
        return ""
    try:
        user, _, info = services.slack_user(installation, slack_user_id)
        if user is not None:
            from apps.canopy_sessions.control import person_name
            return person_name(user)
        info = info or services.slack_profile(installation, slack_user_id)
        return client.display_name(info)
    except Exception:  # noqa: BLE001 — a name is a nicety; the stop must not depend on it
        logger.exception("could not name who stopped")
        return ""


def _stop_from_slack(body: dict) -> HttpResponse:
    """Slack's own Stop button, beside the "Working…" indicator it draws.

    The button exists only because the app subscribes to this event, and it is
    the one control the native indicator carries. Stop the same way canopy's own
    stop does — cancel the turns, then interrupt the terminal, since an agent
    turn is fire-and-continue and a turn-shaped cancel alone would find nothing
    (see canopy_sessions.control.interrupt_session).
    """
    from apps.canopy_sessions import control as session_control

    from . import status

    event = body.get("event") or {}
    installation = services.installation_for(str(body.get("team_id") or event.get("team") or ""))
    if installation is None:
        return JsonResponse({"ok": True})
    channel = str(event.get("channel_id") or event.get("channel") or "")
    thread_ts = str(event.get("thread_ts") or "")
    key = services.thread_key(installation.team_id, channel,
                              thread_ts or services.DM_ANCHOR)
    session = (services.tenant_sessions(installation).select_related("agent")
               .filter(**{f"metadata__{services.SLACK_THREAD_KEY}": key})
               .order_by("-created_at").first())
    if session is None:
        return JsonResponse({"ok": True})
    by = _stopper_name(installation, str(event.get("user") or event.get("user_id") or ""))
    # The ONE stop (`control.stop_session`): the turns when a turn owns the work, else
    # the session — never both, so a second interrupt cannot land after the agent moved on.
    try:
        route = session_control.stop_session(session, by=by)
    except Exception:  # noqa: BLE001 — a stop that half-lands must still settle the indicator
        logger.exception("slack stop failed")
        route = ""
    dest = relay.session_destination(session)
    if dest is not None and route == "session":
        # An agent turn is already DONE once its prompt is delivered, so there is
        # no turn for the status line to turn into "Stopped" — say it in the thread.
        try:
            client.post_message(dest[0].bot_token, channel=dest[1], thread_ts=dest[2],
                                text=f":octagonal_sign: Stopped by {by}." if by else ":octagonal_sign: Stopped.")
        except Exception:  # noqa: BLE001 — the stop landed; the confirmation is best-effort
            logger.exception("could not confirm the Slack stop")
    if dest is not None:
        status.sync_session(session, dest)
    return JsonResponse({"ok": True})
