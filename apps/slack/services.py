"""A Slack message becomes a turn on a chat session.

The shape is the email path's (``harness.session_sync.email_thread_session``): a
Slack thread is a conversation, so it maps to one ``canopy_sessions.Session``
and every message in it is a ``send_message`` on that session. That buys the
whole existing machinery for free — runner routing (``origin="slack"`` is
already a routable source), actor rules (``enqueued_by`` is the linked user),
the session UI — with no Slack-specific execution path.

What this module decides, and nothing else:

* **who** — a workspace member (linked, or matched by Slack profile email),
  who acts as their own account; or anyone else, recorded as a CONTACT and
  answered as one, like an email sender. Being in the Slack workspace grants
  nothing in canopy either way.
* **which agent** — named first word, else the thread's existing agent, else the
  only enabled one. Only agents their owner turned on for Slack are candidates.
* **which session** — keyed on (team, channel, thread), per agent.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field, replace
from urllib.parse import urlencode

import requests
from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.db import IntegrityError, transaction

from apps.agents import refusals, turn_context
from apps.agents.models import Agent
from apps.canopy_sessions import access as session_access
from apps.canopy_sessions import caller_conversation, lineage, send_paths
from apps.canopy_sessions import control as session_control
from apps.canopy_sessions import services as session_services
from apps.canopy_sessions.models import Session
from apps.events import services as events_services
from apps.events.models import Event
from apps.harness import clis, repeat, sensitivity
from apps.harness import initiator as who
from apps.harness import runner_requirements as rr
from apps.harness.ledger import append_events
from apps.harness.models import Turn
from apps.harness.session_sync import readable_title
from apps.workspaces import links
from apps.workspaces import services as wsvc

from . import audience, client, window
from .models import SlackInstallation, SlackUnlinkedNote, SlackUserLink, SlackWorkspaceLink
from .relay import turn_destination

logger = logging.getLogger(__name__)

SLACK_THREAD_KEY = "slack_thread"
LINK_SALT = "canopy.slack.link"
LINK_MAX_AGE = 30 * 60
# A top-level DM to the bot has no thread; the whole DM is one conversation.
DM_ANCHOR = "dm"
#: `/canopy cloud` / `@canopy cloud`: run my waiting work on a cloud runner.
CLOUD_WORD = "cloud"

_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def _setting(name: str) -> str:
    value = (getattr(settings, name, "") or "").strip()
    # The CFN secret containers are born holding "PLACEHOLDER". Reading that as
    # configured would verify every request against a public string.
    return "" if value == "PLACEHOLDER" else value


def signing_secret() -> str:
    return _setting("SLACK_SIGNING_SECRET")


def client_id() -> str:
    return _setting("SLACK_CLIENT_ID")


def client_secret() -> str:
    return _setting("SLACK_CLIENT_SECRET")


def is_configured() -> bool:
    return bool(signing_secret() and client_id() and client_secret())


def public_url(path: str) -> str:
    return settings.CANOPY_PUBLIC_BASE_URL.rstrip("/") + path


def session_url(session: Session) -> str:
    return public_url(f"/w/{session.workspace_id}/sessions/{session.id}")


def settings_url(workspace_id: str) -> str:
    """The workspace's Slack settings page."""
    return public_url(f"/w/{workspace_id}/settings/slack")


def link_url(team_id: str, slack_user_id: str) -> str:
    token = signing.dumps({"t": team_id, "u": slack_user_id}, salt=LINK_SALT)
    return public_url("/auth/slack/link/?" + urlencode({"token": token}))


def read_link_token(token: str) -> tuple[str, str]:
    """(team_id, slack_user_id). Raises ``signing.BadSignature`` (incl. expiry)."""
    data = signing.loads(token, salt=LINK_SALT, max_age=LINK_MAX_AGE)
    return str(data["t"]), str(data["u"])


def thread_key(team_id: str, channel_id: str, anchor: str) -> str:
    return f"slack:{team_id}:{channel_id}:{anchor}"


@dataclass
class Inbound:
    """One human message, from an event or a slash command, already verified."""

    team_id: str
    channel_id: str
    slack_user_id: str
    text: str
    ts: str
    thread_ts: str = ""
    is_dm: bool = False
    #: A plain reply (no mention) inside a thread canopy is already in.
    follow: bool = False
    #: A message canopy already posted for this ask (the slash command's
    #: anchor), which the status line adopts instead of posting a second one.
    adopt_ts: str = ""
    adopt_prefix: str = ""
    #: Slack's file objects on the message (`subtype: file_share`) — downloaded
    #: into session attachments when the turn is sent, see `files.store`.
    files: tuple = ()
    #: The channel's name when the payload carries it (a slash command does; an
    #: event does not). "directmessage"/"privategroup" are Slack's placeholders, not names.
    channel_name: str = ""
    #: What tells this message from others with the same `ts`. A post's reply buttons
    #: all carry the post's `ts`, and each press is a message of its own.
    delivery_key: str = ""

    @property
    def anchor(self) -> str:
        """The thread this message belongs to — and where the answer goes."""
        if self.thread_ts:
            return self.thread_ts
        return DM_ANCHOR if self.is_dm else self.ts

    @property
    def reply_thread_ts(self) -> str:
        return "" if self.anchor == DM_ANCHOR else self.anchor


SENT, NOT_INSTALLED, BLOCKED, NO_AGENT, EMPTY = (
    "sent", "not_installed", "blocked", "no_agent", "empty")
# A reply to a question the agent is blocked on, and the ways that can go.
ANSWERED, NOT_AN_ANSWER, ANSWER_UNDELIVERABLE = "answered", "not_an_answer", "answer_undeliverable"
STALE = "stale"
#: A contact replying in a thread a repo session was shared into.
MEMBERS_ONLY = "members_only"
#: A reply in a thread whose session has since been closed (shared, or Slack-born).
SESSION_CLOSED = "session_closed"
#: The button on a Slack-born thread's "this conversation was closed" notice.
RESTART_CLOSED = "restart_closed"
RESTART_LABEL = "Start a new session with this thread's context"
#: On a closed Slack-born session: the ts of the public notice posted into its
#: thread (said once per closed session), and the latest message it turned away
#: ({"ts", "user", "text"}) — what the button sends when it starts a new session.
RESTART_NOTICE, RESTART_ASK = "slack_restart_notice", "slack_restart_ask"
#: A message into a thread whose conversation is private (sensitive): never sent.
PRIVATE = "private"
#: The agent's access list gives this caller nothing; the turn was written cancelled.
REFUSED = "refused"
#: A `--history N` ask canopy would not, or could not, read the channel for.
WINDOW_REFUSED = "window_refused"
# Sending waiting work to a cloud runner, and the ways that can go.
MOVED, NO_CLOUD, FORBIDDEN, MOVE_FAILED, NOTHING_QUEUED = (
    "moved", "no_cloud", "forbidden", "move_failed", "nothing_queued")
#: `/<agent> read-channel <ask>` started reading; the answer comes when it is done.
READING_CHANNEL = "reading_channel"
#: A `--codex` / `--claude` the agent or the thread cannot run: nothing was sent.
CLI_REFUSED = "cli_refused"
#: Outcomes that are the system working, not refusing — nothing to log.
OK_STATUSES = {SENT, ANSWERED, STALE, MOVED, NOTHING_QUEUED, READING_CHANNEL}


@dataclass
class Outcome:
    status: str
    message: str
    session: Session | None = None
    turn: Turn | None = None
    agent: Agent | None = None
    extra: dict = field(default_factory=dict)
    #: The tenant this message resolved to, when it resolved to one — where its
    #: refusal is logged. See `log_workspace`.
    workspace_id: str | None = None


@dataclass
class Principal:
    """Who is speaking: a workspace member, or a contact. Never both, never neither.

    The same split the web surface makes (`request.user` vs `request.contact`),
    for the same reason: a contact arriving through a user-shaped path would be
    an unspecified permission, not a smaller one.
    """

    user: object = None
    contact: object = None
    assurance: str = ""
    #: Why a Slack sender was answered as a contact (`identity_reason`), written onto
    #: the turn as `origin_ref.slack_identity`. None for a member.
    identity: dict | None = None

    def initiator(self, team_id: str):
        via = f"slack:{team_id}"
        if self.contact is not None:
            return who.for_contact(self.contact, via=via)
        return who.for_user(self.user, via=via, assurance=self.assurance)


def installation_for(team_id: str) -> SlackInstallation | None:
    """The Slack install for this team — if it still serves at least one tenant."""
    inst = SlackInstallation.objects.filter(team_id=team_id).first()
    return inst if inst is not None and inst.links.exists() else None


def installation_for_workspace(workspace_id: str) -> SlackInstallation | None:
    """The Slack this canopy workspace is connected to, or None."""
    return SlackInstallation.objects.filter(links__workspace_id=workspace_id).first()


def tenant_sessions(installation: SlackInstallation):
    """Sessions in the tenants this Slack serves. Every lookup by thread key or
    button goes through this, so an unlinked tenant's rows are unreachable."""
    return Session.objects.filter(workspace_id__in=installation.workspace_ids())


def log_workspace(installation: SlackInstallation, outcome: Outcome | None = None) -> str | None:
    """Where to log something about this message: the tenant it resolved to, else
    the Slack's home (earliest-linked) tenant. Never an access decision."""
    if outcome is not None:
        for candidate in (outcome.workspace_id,
                          getattr(outcome.session, "workspace_id", None),
                          getattr(outcome.agent, "workspace_id", None)):
            if candidate:
                return candidate
    return installation.home_workspace_id


def enabled_agents(installation: SlackInstallation):
    """Agents reachable from this Slack: Slack-enabled, in ANY tenant it serves.
    Slugs are globally unique, so a name picks one agent — and with it, the tenant."""
    return Agent.objects.filter(workspace_id__in=installation.workspace_ids(),
                                slack_enabled=True).order_by("slug")


def strip_mentions(text: str, bot_user_id: str) -> str:
    """Drop the bot's own mention; keep anyone else's, rendered readably; and
    undo Slack's escaping, so the agent reads `R&D`, not `R&amp;D`."""
    def repl(m: re.Match) -> str:
        return "" if m.group(1) == bot_user_id else f"@{m.group(1)}"
    return client.unescape(re.sub(r"\s+", " ", _MENTION.sub(repl, text or "")).strip())


#: What `strip_mentions` leaves of someone else's mention, and Slack's link markup.
_BARE_MENTION = re.compile(r"(?<![\w@])@([UW][A-Z0-9]{8,})\b")
_CHANNEL_LINK = re.compile(r"<#[A-Z0-9]+\|([^<>]+)>")
_LABELLED_LINK = re.compile(r"<[^<>|\s]+\|([^<>]+)>")
_BARE_LINK = re.compile(r"<(https?://[^<>|\s]+)>")


def thread_title(installation: SlackInstallation | None, text: str) -> str:
    """The name of a session started by this message: people by name rather than Slack
    id, links by their label, and one sentence of it (`readable_title`). Asks Slack for
    each name, so never call it inside a transaction."""
    def name(m: re.Match) -> str:
        found = client.display_name(slack_profile(installation, m.group(1))) if installation else ""
        return found or "someone"

    text = _BARE_MENTION.sub(name, _MENTION.sub(r"@\1", text or ""))
    text = _BARE_LINK.sub(r"\1", _LABELLED_LINK.sub(r"\1", _CHANNEL_LINK.sub(r"#\1", text)))
    return readable_title(text) or "Slack thread"


def agent_list(installation: SlackInstallation) -> str:
    slugs = [a.slug for a in enabled_agents(installation)]
    if not slugs:
        return "No agents in this workspace are turned on for Slack yet."
    return "Agents you can talk to here: " + ", ".join(f"`{s}`" for s in slugs) + \
        ". Start your message with one, e.g. `@canopy " + slugs[0] + " summarise this thread`."


#: What every "this went nowhere" reply opens with when no agent was named:
#: people read `@canopy` as a bot that answers, and it is a switchboard.
NOT_AN_AGENT = ("canopy doesn't answer messages itself — it hands each one to an agent, "
                "named as the first word after `@canopy`.")


def unaddressed(installation: SlackInstallation, text: str) -> str:
    """Why a message that named no agent went nowhere, and how to address one.

    A near-miss first word (`@canopy hall …`) is called out by name: a typo
    otherwise reads exactly like "canopy ignored me".
    """
    import difflib

    first = (text or "").partition(" ")[0].rstrip(":,").lower()
    slugs = [a.slug for a in enabled_agents(installation)]
    close = difflib.get_close_matches(first, slugs, n=1, cutoff=0.7) if first else []
    hint = f" `{first}` isn't an agent here — did you mean `{close[0]}`?" if close else \
        " Your message didn't start with one."
    return f"{NOT_AN_AGENT}{hint} {agent_list(installation)}"


def refusal_message(agent: Agent, turn: Turn, *, named: bool, installation: SlackInstallation) -> str:
    """The private note to someone whose ask the agent's interface turned away.

    The public status line only says it was not run; this says why and what to
    do instead — the difference between "Cancelled." and an answer.
    """
    # The refusal's own words (`apps/agents/refusals.py`), as the turn stored them; a turn refused before that
    # record existed has only its note, which says the same.
    stored = turn.resolved_context if isinstance(turn.resolved_context, dict) else {}
    refusal = stored.get("refusal") if isinstance(stored.get("refusal"), dict) else None
    if refusal and refusal.get("why"):
        reason = f"{refusal['why']}. {refusal.get('how_to_fix') or ''}".strip()
        if stored.get("moment") == "claim":
            # Let in when it was sent, refused when a runner came to it (`harness.claim`).
            reason = f"{reason} {refusals.CHANGED_WHILE_QUEUED}"
    else:
        reason = (turn.result_note or "").removeprefix("not run:").strip()
    parts = [f"`{agent.slug}` didn't run this: {reason}"]
    if not named:
        parts.append(f"Your message didn't name an agent, so it went to `{agent.slug}`, the agent "
                     f"this thread was already talking to. {NOT_AN_AGENT}")
    parts.append(agent_list(installation))
    return " ".join(parts)


def tell_refused_at_claim(turn: Turn) -> bool:
    """A Slack message refused when a runner came to it rather than when it was sent (`harness.claim`): its sender
    is told why privately, as they are told of a refusal on the way in (`refusal_message`), now that nobody is
    holding the request open. Only a Slack message from a person whose Slack account is linked to canopy; the
    thread's status line says "not run" for everyone else. Returns whether it was said."""
    agent = turn.acting_agent
    if turn.origin != Turn.ORIGIN_SLACK or agent is None or turn.initiator_user_id is None:
        return False
    dest = turn_destination(turn)
    if dest is None:
        return False
    installation, channel, thread_ts = dest
    link = SlackUserLink.objects.filter(installation=installation, user_id=turn.initiator_user_id).first()
    if link is None:
        return False
    client.post_ephemeral(installation.bot_token, channel=channel, user=link.slack_user_id,
                          text=refusal_message(agent, turn, named=True, installation=installation),
                          thread_ts=thread_ts)
    return True


def slack_profile(installation: SlackInstallation, slack_user_id: str) -> dict:
    """`users.info` for this person, or {} if Slack cannot be reached."""
    try:
        return client.user_info(installation.bot_token, slack_user_id)
    except Exception:  # noqa: BLE001 — unreachable Slack degrades to "a contact we know less about"
        logger.exception("slack users.info failed")
        return {}


def _is_guest(info: dict) -> bool:
    return bool(info.get("is_restricted") or info.get("is_ultra_restricted"))


def is_home_member(installation: SlackInstallation, info: dict) -> bool:
    """A full member of the Slack canopy is installed in — the one case where
    the profile email names the person, because the organisation that owns
    this Slack provisioned it.

    Not a guest, a bot or a deactivated account, and homed in THIS team: a
    Slack Connect visitor posts in our channels with a profile their own org
    controls, and an org that provisions its own accounts can give one any
    address it likes. No profile (Slack unreachable) is not a member.
    """
    return bool(info) and not info.get("is_bot") and not info.get("deleted") \
        and not _is_guest(info) and str(info.get("team_id") or "") == installation.team_id


def auto_link(installation: SlackInstallation, slack_user_id: str, info: dict):
    """Link a Slack user to the canopy user with the same email, if exactly one.

    The manual link page proves exactly this — Slack email equals canopy email —
    plus a click. The click adds friction and no assurance, so it is the
    fallback for someone whose two emails differ. Requiring it first would make
    a first mention look like silence.

    "Same email" is `contacts.services.user_for_verified_email`, as on every channel.
    Only for a full member of this Slack (`is_home_member`): a guest is
    someone the organisation invited in, and a Slack Connect visitor's email is
    their own org's to set — both are answered as a CONTACT whatever it says. Not on an ambiguous match either — two canopy accounts sharing an
    address is not something to resolve by picking one.

    Grants nothing: membership is still checked on every message.
    """
    if not is_home_member(installation, info):
        return None
    email = str((info.get("profile") or {}).get("email") or "").strip()
    if not email:
        return None
    # The account that provably holds the address, by the same rule as every other
    # channel (a VERIFIED allauth email, else an agent's own login) — `User.email` is a
    # free field and proves nothing for a human.
    from apps.contacts.services import user_for_verified_email  # noqa: PLC0415 — only a first Slack message pays for it

    user = user_for_verified_email(email)
    if user is None:
        return None
    link, _ = SlackUserLink.objects.get_or_create(
        installation=installation, slack_user_id=slack_user_id, defaults={"user": user},
    )
    return link.user


def slack_user(installation: SlackInstallation, slack_user_id: str) -> tuple[object, str, dict | None]:
    """(the canopy user this Slack user is, the assurance, the profile if fetched).

    Identity only — which canopy account this is. Whether that account may act
    in a given tenant is `resolve_principal`'s question, asked per message.
    """
    link = (SlackUserLink.objects.select_related("user")
            .filter(installation=installation, slack_user_id=slack_user_id).first())
    if link is not None:
        return link.user, who.SLACK_LINKED, None
    info = slack_profile(installation, slack_user_id)
    return auto_link(installation, slack_user_id, info), who.SLACK_EMAIL, info


def _reaches_through_a_workspace_line(user, agent) -> bool:
    """Does `agent`'s own access list name `user` through their workspace membership?

    A workspace line (`AgentGrant.WORKSPACE`) is the agent admins' explicit
    statement that the people of that workspace (and, with `include_below`, of
    every workspace below it) are the agent's users. Someone it names is one of
    the agent's people even when they are not a member of the agent's OWN
    workspace — a `connect` member on a `dimagi` agent whose list says "everyone
    in dimagi or any workspace below it". They act as their own account, as on
    the web, rather than as an unknown contact the same list then refuses.

    Only role lines count (a host-site line opens a page entry, not the agent),
    and only workspace lines: a domain or contact line names an address, which
    proves no membership."""
    if agent is None or not getattr(user, "is_authenticated", False):
        return False
    from apps.agents import grants  # noqa: PLC0415 — only a non-member's message pays for it

    asker = grants.Identity(user=user, email=str(getattr(user, "email", "") or ""), verified=True)
    found = grants.resolve(agent, asker)
    return any(ln.kind == grants.AgentGrant.WORKSPACE and ln.role for ln in found.lines)


def resolve_principal(installation: SlackInstallation, slack_user_id: str,
                      workspace_id: str, *, agent: Agent | None = None,
                      ) -> tuple[Principal | None, Outcome | None]:
    """A member OF `workspace_id` if we can establish one, otherwise a contact
    of it. Only a blocked contact is turned away.

    `workspace_id` is the tenant this message is ABOUT (its thread's session,
    or the agent it names) — never "the Slack's tenant", because a Slack can
    serve several. A member of tenant A talking to tenant B's agent is B's
    contact, exactly like anyone else outside B.

    Everyone who can post where an agent is invited gets an answer, the way
    anyone who can send an email gets one. What differs is WHAT they are to
    canopy: a member acts as their own account (their session, their routing
    rules); anyone else — a Slack guest, a colleague with no canopy membership —
    is recorded as a contact, whose conversation no member can open and who is
    granted nothing.
    """
    from apps.contacts import services as contacts
    from apps.workspaces.models import Workspace

    user, assurance, info = slack_user(installation, slack_user_id)
    if user is not None and wsvc.is_member(user, workspace_id):
        return Principal(user=user, assurance=assurance), None
    # Not a member of the agent's workspace, but named by the agent's own access list
    # through a workspace they ARE in (a sub-workspace, with `include_below`): the agent's
    # admins made them its user, so they speak as themselves. Only when the message is
    # about that agent in that workspace.
    if (user is not None and agent is not None and agent.workspace_id == workspace_id
            and _reaches_through_a_workspace_line(user, agent)):
        return Principal(user=user, assurance=assurance), None

    if info is None:
        info = slack_profile(installation, slack_user_id)
    profile = info.get("profile") or {}
    contact = contacts.record_slack_user(
        workspace=Workspace.objects.get(pk=workspace_id),
        team_id=installation.team_id,
        slack_user_id=slack_user_id,
        email=str(profile.get("email") or ""),
        display_name=client.display_name(info),
        grade=(contacts.Contact.AUTH_SLACK_MEMBER if is_home_member(installation, info)
               else contacts.Contact.AUTH_SLACK),
    )
    if contact is None or contact.is_blocked:
        return None, Outcome(BLOCKED, "You can't reach agents from this Slack.", workspace_id=workspace_id)
    why = identity_reason(installation, slack_user_id, info, user=user, assurance=assurance,
                          workspace_id=workspace_id)
    return Principal(contact=contact, identity=why), None


#: `identity_reason` codes, in the order `resolve_principal` tests them.
LINKED_NOT_MEMBER = "linked_account_not_a_member"
MATCHED_NOT_MEMBER = "matched_account_not_a_member"
NO_PROFILE = "no_slack_profile"
BOT = "slack_bot"
DEACTIVATED = "slack_account_deactivated"
GUEST = "slack_guest"
OTHER_TEAM = "other_slack_team"
NO_EMAIL = "no_profile_email"
AMBIGUOUS = "email_on_several_accounts"
NO_VERIFIED_ACCOUNT = "no_account_with_verified_email"


def identity_reason(installation: SlackInstallation, slack_user_id: str, info: dict | None, *,
                    user, assurance: str, workspace_id: str) -> dict:
    """Why this Slack user was answered as a CONTACT rather than as a canopy member.

    `resolve_principal` decides in several steps (an existing link, then the
    home-member test, then a verified-email match, then membership) and every
    failure produces the same contact row. This records which step failed and
    the Slack facts it read, so an admin reading the turn (or the agent reading
    its caller envelope) sees the cause instead of inferring it from a grade.
    Logging only: it grants nothing and changes no decision.
    """
    info = info or {}
    profile = info.get("profile") or {}
    email = str(profile.get("email") or "").strip().lower()
    facts = {
        "slack_user_id": slack_user_id,
        "profile_email": email,
        "linked": assurance == who.SLACK_LINKED,
        "is_guest": _is_guest(info) if info else None,
        "is_bot": bool(info.get("is_bot")) if info else None,
        "deleted": bool(info.get("deleted")) if info else None,
        "slack_team": str(info.get("team_id") or "") if info else None,
        "installed_team": installation.team_id,
    }
    near = None
    if user is not None:
        code = LINKED_NOT_MEMBER if facts["linked"] else MATCHED_NOT_MEMBER
        text = (f"Slack resolved to canopy user {user.pk}, who is not a member of workspace "
                f"{workspace_id}.")
        facts["account"] = user.pk
    elif not info:
        code, text = NO_PROFILE, "Slack returned no profile for this user, so no email could be matched."
    elif info.get("is_bot"):
        code, text = BOT, "This Slack user is a bot."
    elif info.get("deleted"):
        code, text = DEACTIVATED, "This Slack account is deactivated."
    elif _is_guest(info):
        code, text = GUEST, ("This Slack account is a guest of the Slack, so its profile email is not "
                             "trusted and no email match was tried. Fix: make them a full Slack member, "
                             "or have them link Slack to canopy by hand.")
    elif facts["slack_team"] != installation.team_id:
        code, text = OTHER_TEAM, (f"This Slack account belongs to team {facts['slack_team'] or '(none)'}, "
                                  f"not {installation.team_id}, so its profile email is not trusted.")
    elif not email:
        code, text = NO_EMAIL, "This Slack profile has no email to match."
    else:
        code, text, near = _email_miss(email)
    out = {**facts, "reason": code, "detail": text}
    if near is not None:
        out["account_email_unverified"] = near
    return out


def unlinked_note(turn: Turn | None) -> str:
    """What to tell the sender of `turn`, privately, or "": a full member of the connected Slack
    whose address no canopy account has verified, so agents answer them as an outside contact.

    Said at most once to a person, ever: the claim is written before the note is sent, so a
    note Slack refuses is not tried again."""
    why = ((turn.origin_ref or {}) if turn is not None else {}).get("slack_identity") or {}
    if why.get("reason") != NO_VERIFIED_ACCOUNT:
        return ""
    team_id, slack_user_id, email = why["installed_team"], why["slack_user_id"], why["profile_email"]
    try:
        with transaction.atomic():
            SlackUnlinkedNote.objects.create(team_id=team_id, slack_user_id=slack_user_id,
                                             email_hash=hashlib.sha256(email.encode()).hexdigest())
    except IntegrityError:
        return ""
    return (f"Canopy doesn't know your Slack account: no canopy account has {email} as a confirmed address, so "
            "agents here answer you as an outside contact and can do less for you. To be recognised, sign in to "
            f"canopy with that address ({public_url('/')}), then send `/canopy link` here. It has to be the same "
            "address in Slack and in canopy. I'll only say this once.")


def _email_miss(email: str) -> tuple[str, str, int | None]:
    """(code, detail, near-match user id) for a profile email no account verifiably holds."""
    holders = EmailAddress.objects.filter(email__iexact=email, verified=True).values_list("user_id", flat=True)
    if len(set(holders)) > 1:
        return AMBIGUOUS, f"{email} is a verified email on several canopy accounts.", None
    near = list(get_user_model().objects.filter(email__iexact=email, is_active=True)
                .values_list("pk", flat=True)[:2])
    if len(near) == 1:
        return (NO_VERIFIED_ACCOUNT,
                f"Canopy account {near[0]} shows {email}, but it is not a VERIFIED login email there "
                "(they likely sign in with a different address). Fix: add and verify it on their "
                "account, or have them link Slack to canopy by hand.", near[0])
    return NO_VERIFIED_ACCOUNT, f"No canopy account has {email} as a verified login email.", None


def named_agent(installation: SlackInstallation, text: str) -> tuple[Agent | None, str]:
    """(the enabled agent the first word names, the rest) — or (None, text)."""
    first, _, rest = text.partition(" ")
    named = enabled_agents(installation).filter(slug__iexact=first.rstrip(":,")).first() if first else None
    return (named, rest.strip()) if named is not None else (None, text)


#: The flags that choose a thread's agent CLI, read only as the ask's first word.
CLI_FLAGS = {f"--{c}": c for c in clis.CLIS} | {"--claude": clis.CLAUDE_CODE}


def cli_flag(prompt: str) -> tuple[str, str]:
    """(the CLI a leading `--codex` / `--claude` asks for, the rest) — or ("", prompt).
    Only the first word: a flag later in the ask is the person's words, not ours."""
    first, _, rest = prompt.partition(" ")
    cli = CLI_FLAGS.get(first.lower())
    return (cli, rest.strip()) if cli else ("", prompt)


def _cli_refusal(agent: Agent, cli: str, key: str) -> Outcome | None:
    """Why this thread cannot run on the `cli` its message asked for, or None. A
    conversation keeps the CLI it started on (its history lives in that CLI's own
    store), so a different one means a new thread."""
    refused = clis.refusal(agent, cli)
    if refused is None:
        current = (Session.objects.filter(agent=agent, **{f"metadata__{SLACK_THREAD_KEY}": key})
                   .exclude(cli="").exclude(cli=cli).values_list("cli", flat=True).first())
        if current:
            refused = (f"This thread runs on {clis.label(current)}, and a conversation keeps the "
                       f"CLI it started on. To use {clis.label(cli)}, start a new thread with "
                       f"`@canopy {agent.slug} --{cli} <your ask>`")
    if refused is None:
        return None
    return Outcome(CLI_REFUSED, f"{refused}. Nothing you wrote here was sent.", agent=agent,
                   workspace_id=agent.workspace_id)


def resolve_agent(installation: SlackInstallation, text: str, key: str) -> tuple[Agent | None, str]:
    """(agent, the prompt with the agent's name removed)."""
    agents = {a.slug.lower(): a for a in enabled_agents(installation)}
    named, rest = named_agent(installation, text)
    if named is not None:
        return named, rest
    existing = (tenant_sessions(installation).filter(agent__slack_enabled=True,
                                       **{f"metadata__{SLACK_THREAD_KEY}": key})
                .select_related("agent").order_by("-created_at").first())
    if existing is not None:
        return existing.agent, text
    if len(agents) == 1:
        return next(iter(agents.values())), text
    return None, text


def has_thread_session(installation: SlackInstallation, inbound: Inbound) -> bool:
    """Whether canopy is already in this thread — the gate on a plain reply."""
    key = thread_key(inbound.team_id, inbound.channel_id, inbound.anchor)
    return tenant_sessions(installation).filter(**{f"metadata__{SLACK_THREAD_KEY}": key}).exists()


def private_refusal(session: Session | None, *, agent: Agent | None = None) -> Outcome | None:
    """A private (sensitive) conversation takes nothing from Slack: its words are
    sealed to its own people, a Slack reply comes from whoever is in the channel,
    and adding them would make them one of its people with no owner's act and no
    key (docs/architecture/tenancy-sensitive-conversations.md § Sensitive conversations). Said plainly, with
    where to go instead. None for an ordinary conversation."""
    if session is None or not sensitivity.is_sensitive(session):
        return None
    url = links.scoped_url_or_none(session.workspace_id, f"/sessions/{session.pk}") or ""
    where = f" Open it in canopy: {url}" if url else " Open it in canopy."
    return Outcome(PRIVATE, "This conversation is private, so canopy does not take messages into "
                   f"it from Slack, and nothing you wrote here was sent.{where}",
                   session=session, agent=agent or session.agent,
                   workspace_id=session.workspace_id)


def thread_session(*, agent: Agent, principal: Principal, key: str, inbound: Inbound,
                   title: str, cli: str = "") -> tuple[Session, bool]:
    """The Session for this (agent, Slack thread) — found, or created once.

    Owned by whoever started the thread: a member as `created_by`, a contact as
    `contact`. Its people are the conversation's (`audience.sync`): every linked
    MEMBER in the Slack channel (or DM) is an editor participant, as anyone there
    can read and write the thread in Slack, and one who leaves the channel leaves
    the session. A contact gains nothing in canopy: they see the thread in Slack,
    which is all a contact is ever given.
    """
    ours = Session.objects.filter(agent=agent, **{f"metadata__{SLACK_THREAD_KEY}": key})
    # A thread whose closed conversation was restarted from its notice holds two
    # sessions; the live one is the thread's. A closed one is still found when it
    # is all there is (naming the agent asks it again).
    existing = (ours.exclude(status=Session.ARCHIVED).order_by("created_at").first()
                or ours.order_by("created_at").first())
    if existing is not None:
        # Never into a private conversation: replying is not being let in
        # (`private_refusal`, which every caller asks next; `audience.sync` skips one).
        _sync_audience(existing, inbound, principal)
        return existing, False
    session = _new_thread_session(agent=agent, principal=principal, key=key, inbound=inbound,
                                  title=thread_title(installation_for(inbound.team_id), title), cli=cli)
    _sync_audience(session, inbound, principal)
    return session, True


def _new_thread_session(*, agent: Agent, principal: Principal, key: str, inbound: Inbound,
                        title: str, cli: str = "") -> Session:
    """A new Session for this (agent, Slack thread), owned by `principal`. No Slack calls."""
    metadata = {
        SLACK_THREAD_KEY: key,
        "slack_team": inbound.team_id,
        "slack_channel": inbound.channel_id,
        "slack_thread_ts": inbound.reply_thread_ts,
    }
    # A contact has no account: `created_by` stays null, exactly like a widget
    # contact's session (contacts.contact_api) — null is what keeps it out of every
    # member's list. The one constructor either way, so a contact's thread is
    # recorded (transcript stamp, provenance) the same as a member's.
    session = session_services.create_session(
        workspace=agent.workspace, created_by=principal.user, agent=agent,
        contact=principal.contact if principal.user is None else None,
        title=title[:200], metadata=metadata, cli=cli,
    )
    return session


def _sync_audience(session: Session, inbound: Inbound, principal: Principal) -> None:
    """The session's people are the conversation's (`audience.sync`). Never fails
    the message: a Slack hiccup costs a late join, not an answer."""
    try:
        audience.sync(session, installation_for(inbound.team_id), poster=principal.user)
    except Exception:  # noqa: BLE001
        logger.exception("slack audience: could not sync session %s", session.pk)


def handle_message(inbound: Inbound) -> Outcome:
    installation = installation_for(inbound.team_id)
    if installation is None:
        return Outcome(NOT_INSTALLED, "This Slack workspace isn't connected to canopy.")
    text = strip_mentions(inbound.text, installation.bot_user_id)
    # `@canopy cloud` — the mention form of `/canopy cloud`. Not on a plain
    # thread reply: there "cloud" is far more likely a word meant for the agent.
    if not inbound.follow and text.lower().rstrip(".!") == CLOUD_WORD:
        return route_mine_to_cloud(installation, inbound.slack_user_id)
    key = thread_key(inbound.team_id, inbound.channel_id, inbound.anchor)
    if not inbound.follow:
        from . import branch, offline

        # `@canopy branch|offline …`, or `@canopy <agent> branch|offline …` to pick
        # that agent's conversation when the thread has more than one. Outside a
        # channel thread a named agent is just being asked: "hal branch out the
        # tests" starts a conversation.
        for_agent, rest = named_agent(installation, text)
        if for_agent is not None and (inbound.is_dm or not inbound.thread_ts):
            for_agent, rest = None, ""
        for check, handle in ((branch.is_branch, branch.handle), (offline.is_offline, offline.handle)):
            wants, ask = check(rest)
            if wants:
                return handle(installation, inbound, ask, for_agent)
    # A thread a repo session was SHARED into (apps/slack/share.py) has no agent
    # to find it by. Naming an agent still asks that agent, as in any thread.
    from .share import bound_repo_session

    shared = bound_repo_session(installation, key)
    if shared is not None and named_agent(installation, text)[0] is None:
        principal, refusal = resolve_principal(installation, inbound.slack_user_id, shared.workspace_id)
        if refusal is not None:
            return refusal
        return _continue_shared(shared, principal, text, inbound)
    agent, prompt = resolve_agent(installation, text, key)
    if agent is None:
        return Outcome(NO_AGENT, unaddressed(installation, text))
    named = named_agent(installation, text)[0] is not None
    if not named:
        closed = _closed_thread_session(agent, key)
        if closed is not None:
            # Nothing named, and the conversation this would continue is over:
            # say so in the thread rather than silently re-waking it — the sender
            # may not even know there was an agent here, let alone that it was
            # closed — and offer to start a new one. Never silence.
            return _closed_notice(installation, closed, agent, inbound, text)
    # The tenant is the agent's — decided by what the message is about, never
    # by the Slack it arrived through, which may serve several tenants.
    principal, refusal = resolve_principal(installation, inbound.slack_user_id, agent.workspace_id, agent=agent)
    if refusal is not None:
        return refusal
    # Brought into a thread that already has a conversation in it: the thread
    # is the ask, so a bare `@canopy hal` there means "pick this up".
    joining = bool(inbound.thread_ts) and not inbound.is_dm and not Session.objects.filter(
        agent=agent, **{f"metadata__{SLACK_THREAD_KEY}": key}).exists()
    cli, prompt = cli_flag(prompt)
    if cli and (refused := _cli_refusal(agent, cli, key)) is not None:
        return refused
    if not prompt and not inbound.files and not joining:
        return Outcome(EMPTY, f"What would you like `{agent.slug}` to do?", agent=agent)
    title = prompt or "Slack thread"
    from . import ingest

    reading, ask = ingest.is_read_channel(prompt)
    if reading:
        # The one way an allow-listed channel is read: a person, here, asking.
        try:
            note = ingest.read_channel(installation=installation, agent=agent, inbound=inbound,
                                       user=principal.user, ask=ask)
        except ingest.IngestError as e:
            return Outcome(WINDOW_REFUSED, str(e), agent=agent, workspace_id=agent.workspace_id)
        return Outcome(READING_CHANNEL, note, agent=agent, workspace_id=agent.workspace_id)
    win, ask = None, prompt
    if window.has_flag(prompt):
        # The agent's tenant decides, not the Slack's: a Slack can serve several.
        link = SlackWorkspaceLink.objects.filter(installation=installation,
                                                 workspace_id=agent.workspace_id).first()
        if link is None or not link.history_enabled:
            return Outcome(WINDOW_REFUSED, "Reading channel history is turned off for this workspace. "
                           "A workspace owner can turn it on in canopy's Slack settings.",
                           agent=agent, workspace_id=agent.workspace_id)
        try:
            win, ask = window.parse(prompt, max_minutes=link.history_max_minutes,
                                    tz=lambda: str(slack_profile(installation, inbound.slack_user_id).get("tz") or ""))
        except window.HistoryFlagError as e:
            return Outcome(WINDOW_REFUSED, str(e), agent=agent, workspace_id=agent.workspace_id)
    # From what the person typed, before any quoted material joins it: a link inside
    # someone else's message is not a request.
    linked = window.thread_links(ask)
    if linked and not window.without_links(ask):
        ask, prompt, title = "", "", "Slack: linked thread"
    if win is not None:
        prompt, refusal = _with_window(installation, principal, agent, inbound, win, ask)
        if refusal is not None:
            return refusal
        title = (f"Slack: last {win.threads} thread{'s' if win.threads != 1 else ''}" if win.threads
                 else f"Slack: last {win.last} messages" if win.last
                 else f"Slack: since {win.since}" if win.since else f"Slack: last {win.minutes} min") \
            + (f" — {ask}" if ask else "")
    session, created = thread_session(agent=agent, principal=principal, key=key, inbound=inbound,
                                      title=title, cli=cli)
    refused = private_refusal(session, agent=agent)
    if refused is not None:
        return refused
    if not created and win is None and _confined_elsewhere(session, agent, principal, inbound):
        return _fork_confined(installation, session, agent, principal, inbound, prompt, named=named,
                              linked=linked)
    if not created and _whole_agent_in_a_callers(session, agent, principal, inbound):
        return _fork_from_caller(installation, session, agent, principal, inbound, prompt, named=named,
                                 linked=linked)
    prompt = _with_links(installation, principal, agent, inbound, linked, prompt)
    if created and win is None and inbound.thread_ts and not inbound.is_dm:
        # Mentioned partway into a thread: the agent starts with the thread so
        # far, not just the line that named it. Only on creation — from here on
        # every message in the thread reaches the session as it is posted.
        prompt = _with_thread(installation, principal, agent, inbound, prompt)
    return _send(session, created, agent, principal, prompt, inbound, named=named)


#: Session metadata on a confined fork: the thread key and session it was split from.
FORKED_FROM_KEY, FORKED_FROM_SESSION = "slack_forked_from", "slack_forked_session"


def _owns(session: Session, principal: Principal) -> bool:
    if principal.user is not None:
        return session.created_by_id == principal.user.pk
    return principal.contact is not None and session.contact_id == principal.contact.pk


def _confined_elsewhere(session: Session, agent: Agent, principal: Principal, inbound: Inbound) -> bool:
    """Would this message run confined in SOMEONE ELSE'S thread session?

    Asked of an unsaved probe turn through THE rule (`turn_context.for_turn`),
    so it cannot disagree with the profile the real turn would be stamped with.
    A confined turn in the owner's conversation reaches nothing of it — it runs
    apart on the runner — yet if it shared the owner's chat session it would queue
    behind the owner's turn and its answer would land in the owner's thread as if it
    were part of it.
    """
    if inbound.is_dm or not inbound.thread_ts or _owns(session, principal):
        return False
    return _access_in(session, agent, principal, inbound.team_id) == turn_context.CONFINED


def _whole_agent_in_a_callers(session: Session, agent: Agent, principal: Principal, inbound: Inbound) -> bool:
    """Would this message run as the whole agent, in a session confined to what a CALLER may do?

    The other way round from `_confined_elsewhere`: the thread is bound to a caller's own
    confined session (their emailed conversation, shared here), which would hold the sender to
    the caller's access. canopy's chat refuses the same send (`caller_conversation.refuse`).
    A thread a contact OPENED is not this: its session is nobody's confined one, and the
    runner keeps each profile's turns apart (`<thread>#<profile>`)."""
    return (principal.user is not None and not session_access.is_content_deleted(session)
            and caller_conversation.is_confined(session)
            and _access_in(session, agent, principal, inbound.team_id) == turn_context.FULL)


def _access_in(session: Session, agent: Agent, principal: Principal, team_id: str) -> str:
    """What a Slack message from `principal` into `session` would reach (`turn_context.FULL`,
    `CONFINED` or `REFUSED`), asked of an unsaved probe turn through THE rule
    (`turn_context.for_turn`), so it cannot disagree with the real turn's stamp."""
    return _context_in(session, agent, principal, team_id).access


def _context_in(session: Session, agent: Agent, principal: Principal, team_id: str):
    probe = Turn(chat_session=session, origin=Turn.ORIGIN_SLACK, origin_ref={},
                 **principal.initiator(team_id).fields())
    return turn_context.for_turn(probe, agent)


def _principal_name(principal: Principal, slack_user_id: str) -> str:
    if principal.user is not None:
        name = (principal.user.get_full_name() or principal.user.email or "").strip()
    else:
        c = principal.contact
        name = (getattr(c, "display_name", "") or getattr(c, "email", "") or "").strip()
    return name or f"<@{slack_user_id}>"


def _link(url: str, label: str) -> str:
    return f"<{url}|{label}>" if url else label


def _fork_confined(installation: SlackInstallation, parent: Session, agent: Agent, principal: Principal,
                   inbound: Inbound, prompt: str, *, named: bool, linked: tuple | list = ()) -> Outcome:
    """Answer a confined reply in a Slack thread OF ITS OWN, and say so in the original.

    The reply gets its own top-level message, its own thread and its own canopy
    session, owned by the person who wrote it — so it runs at once instead of
    queueing behind the owner's turn, its answers do not land in the owner's
    thread, and its later replies continue it there. The original thread gets a
    line linking to it, so the people in it know the message went somewhere.
    One fork per (thread, person): writing in the original thread again
    continues the same fork.
    """
    token = installation.bot_token
    origin_key = (parent.metadata or {}).get(SLACK_THREAD_KEY, "")
    who_name = _principal_name(principal, inbound.slack_user_id)
    owner_q = ({"created_by": principal.user} if principal.user is not None
               else {"contact": principal.contact})
    fork = (Session.objects.filter(agent=agent, **owner_q, **{f"metadata__{FORKED_FROM_KEY}": origin_key})
            .exclude(status=Session.ARCHIVED).order_by("-created_at").first())
    asked_at = client.permalink(token, channel=inbound.channel_id, ts=inbound.ts)
    created = fork is None
    if created:
        root_ts = client.post_message(token, channel=inbound.channel_id, text=(
            f":lock: *{who_name}* asked `{agent.slug}` {_link(asked_at, 'in another thread')}. "
            f"They aren't a member of that conversation in canopy, so `{agent.slug}` answers them "
            "here, in a session of their own. Reply in this thread to continue."))
        fork_inbound = replace(inbound, thread_ts=root_ts, follow=False, adopt_ts="", adopt_prefix="")
        fork, _ = thread_session(agent=agent, principal=principal,
                                 key=thread_key(inbound.team_id, inbound.channel_id, root_ts),
                                 inbound=fork_inbound, title=prompt or "Slack thread")
        fork.metadata = {**(fork.metadata or {}), FORKED_FROM_KEY: origin_key,
                         FORKED_FROM_SESSION: str(parent.pk)}
        fork.save(update_fields=["metadata", "updated_at"])
        # It starts with the thread the person was reading — nothing they
        # cannot already see in Slack, exactly as a mention partway in does.
        prompt = _with_thread(installation, principal, agent, inbound, prompt)
    else:
        root_ts = str((fork.metadata or {}).get("slack_thread_ts") or "")
        fork_inbound = replace(inbound, thread_ts=root_ts, follow=False, adopt_ts="", adopt_prefix="")
    prompt = _with_links(installation, principal, agent, inbound, linked, prompt)
    outcome = _send(fork, created, agent, principal, prompt, fork_inbound, named=named)
    if outcome.status == SENT:
        fork_url = client.permalink(token, channel=inbound.channel_id, ts=root_ts)
        try:
            client.post_message(token, channel=inbound.channel_id, thread_ts=inbound.thread_ts, text=(
                f":twisted_rightwards_arrows: *{who_name}* isn't a member of this conversation in "
                f"canopy, so `{agent.slug}` is answering them in "
                f"{_link(fork_url, 'a separate thread')} (`{outcome.turn.capability or 'confined'}` "
                "mode). Their message does not reach the session here — to bring them in, add them "
                "to the agent's canopy workspace.") if created else (
                f":twisted_rightwards_arrows: Sent to *{who_name}*'s "
                f"{_link(fork_url, 'separate thread')} with `{agent.slug}`."))
        except client.SlackApiError:
            logger.exception("could not point the original Slack thread at its confined fork")
        outcome.extra = {**outcome.extra, "forked_from": str(parent.pk)}
    return outcome


def _fork_from_caller(installation: SlackInstallation, parent: Session, agent: Agent, principal: Principal,
                      inbound: Inbound, prompt: str, *, named: bool, linked: tuple | list = ()) -> Outcome:
    """Answer someone who has the whole agent, writing in a CALLER's thread, as themselves.

    The Slack form of `continue_as_yourself`: a thread and session of their own, whose first
    message quotes the caller's conversation as material others wrote. The caller's session is
    left as it was. One per (thread, person), like `_fork_confined`."""
    token, user = installation.bot_token, principal.user
    origin_key = (parent.metadata or {}).get(SLACK_THREAD_KEY, "")
    who_name = _principal_name(principal, inbound.slack_user_id)
    caller = caller_conversation.caller_name(parent) or "someone else"
    own = next((s for s in Session.objects.filter(agent=agent, created_by=user,
                                                  **{f"metadata__{FORKED_FROM_KEY}": origin_key})
                .exclude(status=Session.ARCHIVED).order_by("-created_at")
                if not caller_conversation.is_confined(s)), None)
    created = own is None
    if created:
        asked_at = client.permalink(token, channel=inbound.channel_id, ts=inbound.ts)
        root_ts = client.post_message(token, channel=inbound.channel_id, text=(
            f":twisted_rightwards_arrows: *{who_name}* asked `{agent.slug}` {_link(asked_at, 'in another thread')}. "
            f"That conversation is held to {caller}'s access, so `{agent.slug}` answers *{who_name}* here, "
            "with their own. Reply in this thread to continue."))
    else:
        root_ts = str((own.metadata or {}).get("slack_thread_ts") or "")
    own_inbound = replace(inbound, thread_ts=root_ts, follow=False, adopt_ts="", adopt_prefix="")
    if created:
        own, _ = thread_session(agent=agent, principal=principal,
                                key=thread_key(inbound.team_id, inbound.channel_id, root_ts),
                                inbound=own_inbound, title=prompt or parent.title or "Slack thread")
        own.metadata = {**(own.metadata or {}), FORKED_FROM_KEY: origin_key, FORKED_FROM_SESSION: str(parent.pk)}
        own.save(update_fields=["metadata", "updated_at"])
        binding = getattr(parent, "runner_binding", None)
        lineage.link(own, parent, relation=lineage.BRANCH,
                     claude_session=getattr(binding, "transcript_id", "") or "", by=user)
        # It carries the caller's words on, so it is held to what their conversation requires.
        session_services.add_runner_requirements(own, rr.requirements_of_session(parent))
        # Never more than they can already read: else only the Slack thread they wrote in.
        prompt = (lineage.quoted_prompt(parent, prompt, caller=caller, unseen=False)
                  if session_access.can_read(user, parent)
                  else _with_thread(installation, principal, agent, inbound, prompt))
    prompt = _with_links(installation, principal, agent, inbound, linked, prompt)
    outcome = _send(own, created, agent, principal, prompt, own_inbound, named=named)
    if outcome.status == SENT:
        where = _link(client.permalink(token, channel=inbound.channel_id, ts=root_ts), "a separate thread")
        try:
            client.post_message(token, channel=inbound.channel_id, thread_ts=inbound.thread_ts, text=(
                f":twisted_rightwards_arrows: This conversation is held to {caller}'s access, so `{agent.slug}` "
                f"is answering *{who_name}* in {where}, with their own."))
        except client.SlackApiError:
            logger.exception("could not point a caller's Slack thread at the one that answers its member")
        outcome.extra = {**outcome.extra, "forked_from": str(parent.pk)}
    return outcome


def _closed_thread_session(agent: Agent, key: str) -> Session | None:
    """This agent's conversation in the thread, if it is over: its newest closed
    session — unless a live one has taken the thread over since (a restart)."""
    ours = Session.objects.filter(agent=agent, **{f"metadata__{SLACK_THREAD_KEY}": key})
    if ours.exclude(status=Session.ARCHIVED).exists():
        return None
    return ours.filter(status=Session.ARCHIVED).order_by("-created_at").first()


def _restart_blocks(text: str, closed: Session) -> list[dict]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}},
        {"type": "actions", "block_id": "restart_closed", "elements": [{
            "type": "button", "action_id": RESTART_CLOSED, "style": "primary",
            "value": json.dumps({"s": str(closed.pk)}),
            "text": {"type": "plain_text", "text": RESTART_LABEL},
        }]},
    ]


def _closed_notice(installation: SlackInstallation, closed: Session, agent: Agent,
                   inbound: Inbound, text: str) -> Outcome:
    """A message (naming no agent) into a thread whose conversation was closed.

    Nothing is sent and no session is started on its own. The FIRST such message
    gets a public notice in the thread, with a button that starts a new session
    with this thread's context (`restart_from_click`) — so the thread does not
    read as silence to everyone in it. Every later one gets a private pointer to
    that notice. The message is remembered on the closed session as the ask the
    button sends: always the latest, as the earlier ones are in the thread it reads.
    """
    refused = private_refusal(closed, agent=agent)
    if refused is not None:
        return refused
    token = installation.bot_token
    channel = inbound.channel_id
    thread_ts = inbound.reply_thread_ts
    ask = {"ts": inbound.ts, "user": inbound.slack_user_id, "text": (text or "")[:4000]}
    notice_text = (f":lock: This conversation with `{agent.slug}` was closed, so "
                   f"<@{inbound.slack_user_id}>'s message didn't reach it. To pick it back up, start "
                   f"a new session with `{agent.slug}` that reads this thread so far — or name the "
                   f"agent: `@canopy {agent.slug} <your ask>`.")
    posted_ts = ""
    with transaction.atomic():
        # Locked: two replies racing in must post ONE notice between them.
        locked = Session.objects.select_for_update().get(pk=closed.pk)
        meta = dict(locked.metadata or {})
        meta[RESTART_ASK] = ask
        notice_ts = str(meta.get(RESTART_NOTICE) or "")
        if not notice_ts:
            try:
                posted_ts = client.post_message(token, channel=channel, thread_ts=thread_ts,
                                                text=notice_text, blocks=_restart_blocks(notice_text, locked))
            except client.SlackApiError:
                logger.exception("could not post a Slack closed-conversation notice")
            if posted_ts:
                meta[RESTART_NOTICE] = posted_ts
        locked.metadata = meta
        locked.save(update_fields=["metadata", "updated_at"])
    if posted_ts:
        # The public notice IS the answer; nothing private to add.
        return Outcome(SESSION_CLOSED, "", session=closed, agent=agent,
                       workspace_id=closed.workspace_id,
                       extra={"notice_ts": posted_ts,
                              "log": f"posted a closed-conversation notice for `{agent.slug}`"})
    if notice_ts:
        where = _link(client.permalink(token, channel=channel, ts=notice_ts), "the notice in this thread")
        return Outcome(SESSION_CLOSED, (
            f"This thread's conversation with `{agent.slug}` was closed, so your message didn't reach "
            f"it. Press *{RESTART_LABEL}* on {where} to pick it back up, or start with its name: "
            f"`@canopy {agent.slug} <your ask>`."),
            session=closed, agent=agent, workspace_id=closed.workspace_id)
    # The notice could not be posted (e.g. canopy was removed from the channel):
    # the sender is still told, privately.
    return Outcome(SESSION_CLOSED, (
        f"This thread's conversation with `{agent.slug}` was closed, so your message wasn't sent "
        f"anywhere. To ask `{agent.slug}` again, start with its name: "
        f"`@canopy {agent.slug} <your ask>`. {NOT_AN_AGENT}"),
        session=closed, agent=agent, workspace_id=closed.workspace_id)


def _resolve_restart_notice(installation: SlackInstallation, channel_id: str, message_ts: str,
                            text: str) -> None:
    """Rewrite the notice without its button, so it cannot start anything again."""
    if not message_ts:
        return
    try:
        client.update_message(installation.bot_token, channel=channel_id, ts=message_ts, text=text,
                              blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}}])
    except Exception:  # noqa: BLE001 — the session started; a stale-looking button is cosmetic
        logger.exception("could not rewrite a Slack closed-conversation notice")


def restart_from_click(installation: SlackInstallation, *, slack_user_id: str, channel_id: str,
                       message_ts: str, action: dict) -> Outcome:
    """The **Start a new session with this thread's context** button on a closed notice.

    Starts a NEW session for the CLICKER with the closed conversation's agent, in
    the same thread, seeded with the thread so far (`_with_thread`) and the latest
    message the closed conversation turned away. Everything the click names is
    re-checked: the session must be this workspace's and this channel's closed
    Slack session, and the clicker is judged exactly as if they had written the
    message — `resolve_principal`, `private_refusal`, and the access rule (no
    access: nothing starts; confined in someone else's conversation: the
    separate-thread fork a confined reply gets). One session per thread: a second
    click, by anyone, finds the first one's session and starts nothing.
    """
    try:
        value = json.loads(action.get("value") or "{}")
    except ValueError:
        value = {}
    closed = _slack_session(installation, value.get("s"), channel_id)
    if closed is None or closed.agent is None or closed.status != Session.ARCHIVED:
        return Outcome(STALE, "That conversation is no longer here.")
    agent = closed.agent
    meta = closed.metadata or {}
    key = str(meta.get(SLACK_THREAD_KEY) or "")
    if not agent.slack_enabled or not key:
        return Outcome(STALE, f"`{agent.slug}` can't be reached from Slack any more.")
    refused = private_refusal(closed, agent=agent)
    if refused is not None:
        return refused
    principal, refusal = resolve_principal(installation, slack_user_id, agent.workspace_id, agent=agent)
    if refusal is not None:
        return refusal
    is_dm = key.endswith(f":{DM_ANCHOR}")
    thread_ts = str(meta.get("slack_thread_ts") or "")
    ask = meta.get(RESTART_ASK) or {}
    prompt = str(ask.get("text") or "")
    inbound = Inbound(team_id=installation.team_id, channel_id=channel_id, slack_user_id=slack_user_id,
                      text=prompt, ts=str(ask.get("ts") or message_ts), thread_ts=thread_ts, is_dm=is_dm)
    ctx = _context_in(closed, agent, principal, installation.team_id)
    reach = ctx.access
    if reach == turn_context.REFUSED:
        # The refusal's own words (`apps/agents/refusals.py`), as every other channel says them.
        return Outcome(REFUSED, f"`{agent.slug}` didn't start a new session: {ctx.refusal.text}",
                       session=closed, agent=agent, workspace_id=agent.workspace_id)
    if reach == turn_context.CONFINED and thread_ts and not is_dm and not _owns(closed, principal):
        # The same as a confined reply into someone else's conversation: answered
        # in a separate thread of the clicker's own; the button stays for others.
        return _fork_confined(installation, closed, agent, principal, inbound, prompt, named=True)
    started = (f":arrow_forward: <@{slack_user_id}> started a new session with `{agent.slug}` "
               "from this thread. Reply in the thread to continue it.")
    title = thread_title(installation, prompt)
    with transaction.atomic():
        # Locked: a double click, or two people clicking, start one session.
        Session.objects.select_for_update().get(pk=closed.pk)
        live = (Session.objects.filter(agent=agent, **{f"metadata__{SLACK_THREAD_KEY}": key})
                .exclude(status=Session.ARCHIVED).order_by("created_at").first())
        session = None
        if live is None:
            session = _new_thread_session(agent=agent, principal=principal, key=key,
                                          inbound=replace(inbound, follow=False),
                                          title=title, cli=closed.cli)
    if session is None:
        _resolve_restart_notice(installation, channel_id, message_ts,
                                f":arrow_forward: A new session with `{agent.slug}` was started from "
                                "this thread. Reply in the thread to continue it.")
        return Outcome(STALE, f"A new session with `{agent.slug}` is already going in this thread — "
                       "reply in the thread to continue it.", session=live, agent=agent)
    _sync_audience(session, inbound, principal)
    if thread_ts and not is_dm:
        prompt = _with_thread(installation, principal, agent, inbound, prompt)
    elif not prompt:
        prompt = window.DEFAULT_ASK
    outcome = _send(session, True, agent, principal, prompt, inbound, named=True)
    if outcome.status in (SENT, REFUSED):
        _resolve_restart_notice(installation, channel_id, message_ts, started)
    return outcome


def deliver_channel_read(inbound: Inbound, agent: Agent, material: str, ask: str) -> Outcome:
    """Send a finished `read-channel` read to the agent: the channel since its last
    read, then the ask, in the thread of the command that asked for it. The sender
    is checked again — they may have lost access while the channel was read."""
    installation = installation_for(inbound.team_id)
    if installation is None:
        return Outcome(NOT_INSTALLED, "This Slack workspace isn't connected to canopy.")
    principal, refusal = resolve_principal(installation, inbound.slack_user_id, agent.workspace_id, agent=agent)
    if refusal is not None:
        return refusal
    key = thread_key(inbound.team_id, inbound.channel_id, inbound.anchor)
    session, created = thread_session(agent=agent, principal=principal, key=key, inbound=inbound,
                                      title="Slack: read-channel" + (f" — {ask}" if ask else ""))
    return _send(session, created, agent, principal, f"{material}\n\n{ask or window.DEFAULT_ASK}", inbound)


def _with_window(installation: SlackInstallation, principal: Principal, agent: Agent,
                 inbound: Inbound, win: window.Window, ask: str) -> tuple[str, Outcome | None]:
    """The ask, with the channel's window in front of it (see `window`): its last
    `win.minutes`, or its newest `win.last` messages or `win.threads` threads however old.

    Members only: the window can hold a private channel's messages, and a
    contact's session is one no member can open — nobody could check what it
    was handed. The channel is `inbound.channel_id`, from the verified event.
    """
    if principal.user is None:
        return "", Outcome(WINDOW_REFUSED, "Only members of this canopy workspace can ask an agent "
                           "to read the channel's history.", agent=agent, workspace_id=agent.workspace_id)
    if inbound.is_dm:
        return "", Outcome(WINDOW_REFUSED, "`--history` works in a channel, not a DM — mention "
                           f"`{agent.slug}` in the channel the conversation is in.", agent=agent,
                           workspace_id=agent.workspace_id)
    try:
        lines = window.fetch(installation.bot_token, channel_id=inbound.channel_id, minutes=win.minutes,
                             thread_ts=inbound.thread_ts, skip_ts=inbound.ts, last=win.last, threads=win.threads)
    except client.SlackApiError as e:
        _record_window(agent, principal, inbound, win, 0, error=e.error)
        return "", Outcome(WINDOW_REFUSED, f"canopy couldn't read this channel ({e.error}). "
                           "If it's private, invite the canopy app to it first.", agent=agent,
                           workspace_id=agent.workspace_id)
    _record_window(agent, principal, inbound, win, window.count(lines))
    material = window.render(installation.bot_token, lines, channel_id=inbound.channel_id, win=win)
    return f"{material}\n\n{ask or window.DEFAULT_ASK}", None


def _with_thread(installation: SlackInstallation, principal: Principal, agent: Agent,
                 inbound: Inbound, ask: str) -> str:
    """The ask, with the thread it was made in in front of it (`window.fetch_thread`).

    Unlike `--history`, this reads nothing the sender is not already looking at:
    the one thread they just posted in, so it needs no flag, no workspace policy
    and no membership. A thread canopy cannot read does not lose the ask — it is
    sent bare, with a line saying the earlier messages could not be read.
    """
    try:
        lines, omitted = window.fetch_thread(installation.bot_token, channel_id=inbound.channel_id,
                                             thread_ts=inbound.thread_ts, skip_ts=inbound.ts)
    except client.SlackApiError as e:
        _record_thread_read(agent, principal, inbound, 0, error=e.error)
        note = (f"(You were mentioned partway into a Slack thread, but canopy couldn't read the "
                f"earlier messages: {e.error}.)")
        return f"{note}\n\n{ask or window.DEFAULT_ASK}"
    n = window.count(lines)
    _record_thread_read(agent, principal, inbound, n)
    if not n:
        return ask or window.DEFAULT_ASK
    material = window.render_thread(installation.bot_token, lines, channel_id=inbound.channel_id,
                                    thread_ts=inbound.thread_ts, omitted=omitted)
    return f"{material}\n\n{ask or window.DEFAULT_ASK}"


def _with_links(installation: SlackInstallation, principal: Principal, agent: Agent, inbound: Inbound,
                linked: list[window.ThreadLink] | tuple, ask: str) -> str:
    """The ask, with the threads it linked in front of it (see `window`).

    A link canopy won't or can't read never loses the ask: the agent is told why
    and tells the person. The thread the ask was made in is already the agent's.
    """
    links_ = [ln for ln in linked if (ln.channel_id, ln.thread_ts) != (inbound.channel_id, inbound.thread_ts)]
    if not links_:
        return ask or (window.DEFAULT_ASK if linked else "")
    parts = []
    for i, ln in enumerate(links_):
        if i >= window.LINK_CEILING:
            why = f"canopy reads at most {window.LINK_CEILING} linked threads from one message"
        else:
            why = _link_refusal(installation, principal, agent, inbound, ln)
        if why is None:
            try:
                lines, omitted = window.fetch_thread(installation.bot_token, channel_id=ln.channel_id,
                                                     thread_ts=ln.thread_ts, skip_ts=inbound.ts)
                parts.append(window.render_linked(installation.bot_token, lines, channel_id=ln.channel_id,
                                                  thread_ts=ln.thread_ts, omitted=omitted))
                _record_link_read(agent, principal, inbound, ln, window.count(lines))
                continue
            except (client.SlackApiError, client.RateLimited, requests.RequestException) as e:
                why = _read_failure(e)
        _record_link_read(agent, principal, inbound, ln, 0, error=why)
        parts.append(f"(The person linked a Slack thread, {ln.url}, and canopy did not read it: {why}. "
                     "Tell them, since you have not seen it.)")
    return "\n\n".join([*parts, ask or window.DEFAULT_ASK])


def _read_failure(e: Exception) -> str:
    error = getattr(e, "error", "") or type(e).__name__
    return f"Slack answered {error}. If the channel is private, the canopy app must be invited to it first"


def _link_refusal(installation: SlackInstallation, principal: Principal, agent: Agent, inbound: Inbound,
                  ln: window.ThreadLink) -> str | None:
    """Why this person's link to this thread won't be read here, or None if it will.

    Anything canopy hands over is answered where the ask was made, so the question
    is who is there as well as who asked: the asker must be in the linked channel,
    and a private channel's thread goes only to that channel or the asker's DM.
    """
    if principal.user is None:
        return "only members of this canopy workspace can have an agent read a linked thread"
    settings_link = SlackWorkspaceLink.objects.filter(installation=installation,
                                                      workspace_id=agent.workspace_id).first()
    if settings_link is None or not settings_link.history_enabled:
        return "reading channel history is turned off for this workspace"
    if ln.channel_id == inbound.channel_id:
        return None
    if ln.channel_id.startswith("D"):
        return "canopy does not read direct messages from a link"
    try:
        if not client.is_channel_member(installation.bot_token, ln.channel_id, inbound.slack_user_id):
            return "the person asking is not a member of that channel"
        info = client.channel_info(installation.bot_token, ln.channel_id)
    except (client.SlackApiError, client.RateLimited, requests.RequestException) as e:
        return _read_failure(e)
    if info.get("is_im"):
        return "canopy does not read direct messages from a link"
    if (info.get("is_private") or info.get("is_mpim")) and not inbound.is_dm:
        return ("that channel is private and this one is not the same channel, so its messages would "
                "be answered in front of other people. Ask in that channel, or in a DM with canopy")
    return None


def _record_link_read(agent: Agent, principal: Principal, inbound: Inbound, ln: window.ThreadLink, n: int,
                      *, error: str = "") -> None:
    """Every linked read, or refusal to read, leaves a row: who, which thread, how much."""
    who = principal.user.email if principal.user is not None else f"contact {inbound.slack_user_id}"
    try:
        events_services.record([{
            "source": "slack",
            "kind": "slack.link_read" if not error else "slack.link_refused",
            "level": Event.INFO if not error else Event.WARN,
            "key": f"link:{ln.channel_id}:{ln.thread_ts}:{inbound.ts}",
            "summary": (f"{who} linked a thread in <#{ln.channel_id}> for {agent.slug} from "
                        f"<#{inbound.channel_id}>: " + (f"not read ({error})" if error else f"{n} message(s)"))[:500],
            "payload": {"team": inbound.team_id, "channel": ln.channel_id, "thread_ts": ln.thread_ts,
                        "asked_in": inbound.channel_id, "ts": inbound.ts,
                        "user": principal.user.pk if principal.user is not None else None,
                        "agent": agent.slug, "messages": n, "error": error},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 — bookkeeping must not fail the ask
        logger.exception("could not record a linked Slack thread read")


def _record_thread_read(agent: Agent, principal: Principal, inbound: Inbound, n: int,
                        *, error: str = "") -> None:
    """Every thread read leaves a row, like a window read (`_record_window`)."""
    who = principal.user.email if principal.user is not None else f"contact {inbound.slack_user_id}"
    try:
        events_services.record([{
            "source": "slack",
            "kind": "slack.thread_read" if not error else "slack.thread_read_failed",
            "level": Event.INFO if not error else Event.WARN,
            "key": f"thread:{inbound.channel_id}:{inbound.ts}",
            "summary": (f"{who} brought {agent.slug} into a thread in <#{inbound.channel_id}>: "
                        + (f"could not read it ({error})" if error else f"{n} earlier message(s)"))[:500],
            "payload": {"team": inbound.team_id, "channel": inbound.channel_id, "ts": inbound.ts,
                        "thread_ts": inbound.thread_ts,
                        "user": principal.user.pk if principal.user is not None else None,
                        "agent": agent.slug, "messages": n, "error": error},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 — bookkeeping must not fail the ask
        logger.exception("could not record a Slack thread read")


def _record_window(agent: Agent, principal: Principal, inbound: Inbound, win: window.Window, n: int,
                   *, error: str = "") -> None:
    """Every read leaves a row: who asked, which channel, how far back, how much."""
    try:
        events_services.record([{
            "source": "slack",
            "kind": "slack.window_read" if not error else "slack.window_failed",
            "level": Event.INFO if not error else Event.WARN,
            "key": f"window:{inbound.channel_id}:{inbound.ts}",
            "summary": (f"{principal.user.email} read {window.describe(win)} of <#{inbound.channel_id}> "
                        f"for {agent.slug}: " + (f"failed ({error})" if error else f"{n} message(s)"))[:500],
            "payload": {"team": inbound.team_id, "channel": inbound.channel_id, "ts": inbound.ts,
                        "user": principal.user.pk, "agent": agent.slug, "minutes": win.minutes,
                        "since": win.since, "last": win.last, "threads": win.threads,
                        "messages": n, "error": error},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 — bookkeeping must not fail the ask
        logger.exception("could not record a Slack window read")


#: The TurnEvent kind that logs why a Slack sender was a contact (`identity_reason`).
IDENTITY_EVENT = "slack_identity"


def _log_identity(turn, principal: Principal) -> None:
    """Put `principal.identity` in the turn's history (`read_turn_events`). Never raises."""
    if turn is None or principal.identity is None:
        return
    try:
        append_events(turn, [{"kind": IDENTITY_EVENT, "payload": principal.identity}])
    except Exception:  # noqa: BLE001 — a log line is not worth failing someone's message
        logger.exception("could not log the Slack identity for turn %s", turn.pk)


def _continue_shared(session: Session, principal: Principal, text: str, inbound: Inbound) -> Outcome:
    """A reply in a thread a repo session was bound to by a share.

    Members only. A Slack-born thread always has an agent whose owner opted in
    to answering whoever writes there; a repo session is somebody's own Claude
    Code session, usually running with permissions bypassed, and a Slack guest
    must not be able to type into it.
    """
    refused = private_refusal(session)
    if refused is not None:
        return refused
    if principal.user is None:
        return Outcome(MEMBERS_ONLY, "Only members of this canopy workspace can reply into this session.",
                       session=session)
    if not text and not inbound.files:
        return Outcome(EMPTY, "What would you like this session to do?", session=session)
    _sync_audience(session, inbound, principal)
    return _send(session, False, None, principal, text, inbound)


def choice_refusal(session: Session, principal: Principal) -> Outcome | None:
    """Why a reply button (`choices.py`) pressed by `principal` must not act, or None.

    The rule a typed reply lives under, asked before anything is claimed. A typed
    reply from someone who may not steer the session goes somewhere harmless (a
    confined fork of their own, or a refusal); a button has no such place to go,
    because it stands for a choice in THIS conversation. So it does not act, and
    stays for someone it can act for.
    """
    refused = private_refusal(session)
    if refused is not None:
        return refused
    agent = session.agent
    if agent is None:
        if principal.user is None:
            return Outcome(MEMBERS_ONLY, "Only members of this canopy workspace can answer this session. "
                           "Your click did nothing.", session=session)
        return None
    if not agent.slack_enabled:
        return Outcome(NO_AGENT, f"`{agent.slug}` isn't turned on for Slack. Your click did nothing.",
                       session=session, agent=agent)
    if not _owns(session, principal) and _access_in(session, agent, principal, session_team(session)) != turn_context.FULL:
        return Outcome(MEMBERS_ONLY, f"You aren't a member of this conversation in canopy, so `{agent.slug}` "
                       "can't take this choice from you. Your click did nothing.", session=session, agent=agent)
    return None


def session_team(session: Session) -> str:
    return str((session.metadata or {}).get("slack_team") or "")


def deliver_choice(session: Session, principal: Principal, text: str, inbound: Inbound) -> Outcome:
    """A reply button's words, into its session: what a typed reply does once it
    has found the session it belongs to. It starts past the parsing of a typed
    message on purpose. Agent-written words must not name another agent, read a
    channel or set a CLI with the authority of the person who pressed the button."""
    if session.agent is None:
        return _continue_shared(session, principal, text, inbound)
    _sync_audience(session, inbound, principal)
    return _send(session, False, session.agent, principal, text, inbound, named=False)


def _adoption_ref(inbound: Inbound) -> dict | None:
    """The slash command's anchor, in the shape `status.adoption` reads."""
    from . import status

    if not inbound.adopt_ts:
        return None
    return {status.ORIGIN_REF_KEY: {"adopt_ts": inbound.adopt_ts,
                                    "prefix": inbound.adopt_prefix}}


#: What Slack's slash-command payload says for a channel that has no name to give.
_NOT_A_CHANNEL_NAME = frozenset({"directmessage", "privategroup", "mpdm"})


def _remember_location(session: Session, inbound: Inbound) -> None:
    """Cache where in Slack this conversation is, for the agent's caller envelope
    (`location.py`). Before the turn is enqueued, so the claim that follows reads it.
    Best-effort: a lookup that fails names nothing and holds nothing up."""
    from . import location

    try:
        name = inbound.channel_name if inbound.channel_name not in _NOT_A_CHANNEL_NAME else ""
        if name:
            location.remember(session, channel_name=name)
        location.fill(session, installation_for(inbound.team_id))
    except Exception:  # noqa: BLE001
        logger.exception("could not record a Slack conversation's location")


def _send(session: Session, created: bool, agent: Agent | None, principal: Principal, prompt: str,
          inbound: Inbound, *, named: bool = True, out_of: Turn | None = None) -> Outcome:
    """`out_of`: the turn this one takes on the work of (`offline`), whose limits it keeps."""
    refused = private_refusal(session, agent=agent)
    if refused is not None:
        return refused
    # A SHARED session that has been closed has no one left to answer: say so
    # instead of queueing a turn nothing will ever take. (A closed Slack-born one
    # reaches here only when a message NAMES its agent, which asks it again; an
    # unnamed reply gets `_closed_notice` and never gets this far.)
    if session.status == Session.ARCHIVED and (session.metadata or {}).get("slack_shared_by"):
        return Outcome(SESSION_CLOSED, "This session was closed, so replies here no longer reach it. "
                       "Ask its owner to share a new one.", session=session, agent=agent)
    # Held to a CLI its agent no longer runs: nothing would ever take the turn.
    if (why := clis.conversation_refusal(session)) is not None:
        return Outcome(CLI_REFUSED, f"{why} Nothing you wrote here was sent.",
                       session=session, agent=agent)
    if not created and not inbound.files:
        answered = _answer_if_waiting(session, agent, prompt)
        if answered is not None:
            return answered
    origin_ref = _adoption_ref(inbound)
    if inbound.files:
        from . import files

        stored, notes = files.store(installation_for(inbound.team_id), session, principal.user,
                                    inbound.files)
        if stored:
            origin_ref = {**(origin_ref or {}), "attachments": stored}
        prompt = "\n\n".join(p for p in (prompt, *notes) if p) or "(sent an attachment)"
    if principal.identity is not None:
        origin_ref = {**(origin_ref or {}), "slack_identity": principal.identity}
    initiator = principal.initiator(inbound.team_id)
    if out_of is not None:
        initiator, held = repeat.again(out_of, as_=initiator)
        origin_ref = {**(origin_ref or {}), **held}
    _remember_location(session, inbound)
    _message, turn = send_paths.send_from(
        "slack",
        session=session,
        text=prompt,
        # No site's token behind a Slack event: nothing to stamp. A floor an
        # earlier site send set stays (the stamp only grows).
        runner_requirements=(),
        # Slack is never a sensitive conversation's chat surface (`private_refusal`).
        chat_surface=False,
        # A contact has no account; enqueue_turn ignores an anonymous user, so
        # the turn carries no `enqueued_by` and the initiator names the contact.
        user=principal.user or AnonymousUser(),
        # Slack redelivers an event it thinks we missed; the same message must
        # collapse onto the same turn rather than asking the agent twice.
        client_id=f"slack:{inbound.channel_id}:{inbound.delivery_key or inbound.ts}",
        origin=Turn.ORIGIN_SLACK,
        initiator=initiator,
        # What the status line needs from THIS request, written onto the turn so
        # the line can be posted from the enqueue signal like every other
        # channel's — see `status.adoption`.
        origin_ref=origin_ref,
    )
    _log_identity(turn, principal)
    if turn is not None and turn.status == Turn.CANCELLED and agent is not None:
        # Written already-cancelled: the agent's access list gives this caller
        # nothing (harness `_apply_capability`). The public line says "not run";
        # the sender is owed the why, privately.
        return Outcome(REFUSED, refusal_message(agent, turn, named=named,
                                                installation=installation_for(inbound.team_id)),
                       session=session, turn=turn, agent=agent)
    # The public status line in the thread IS the acknowledgement: it says at
    # once whether a live runner is taking this or it is stuck, and carries the
    # canopy link for a member. Posted for every message, not just the first —
    # "is anything happening?" is a per-message question. It is posted by the
    # `turn_status_changed` receiver (signals.py), which fires post-commit inside
    # `enqueue_turn` — not here, so a Slack ask and one continued from the web
    # reach the thread by the same path.
    name = f"`{agent.slug}`" if agent is not None else "the session"
    if principal.user is None:
        # A contact cannot open canopy, so a link would be a dead end.
        note = f"Sent to {name} — the reply will come back here."
    else:
        note = f"Sent to {name} — the reply will come back here. Also on canopy: {session_url(session)}"
    return Outcome(SENT, note, session=session, turn=turn, agent=agent,
                   extra={"new_session": created})


def _slack_session(installation: SlackInstallation, session_id, channel_id: str) -> Session | None:
    """The session a button names — only if it is THIS workspace's and this
    channel's Slack session. A click is a claim about which session to act on,
    and it is re-checked, never trusted."""
    if not session_id:
        return None
    try:
        return (tenant_sessions(installation).select_related("agent")
                .filter(pk=session_id,
                        metadata__slack_team=installation.team_id,
                        metadata__slack_channel=channel_id)
                .first())
    except Exception:  # noqa: BLE001 — a malformed id is just "no such session"
        return None


def _move_to_cloud(session: Session, user, via: str) -> Outcome:
    """Move this session's queued turns to a live cloud runner, if `user` may.

    The gate is `can_administer_runner` on the CLOUD box: running work there
    spends that box's credentials, which is exactly what its admin grant is for.
    Being a workspace member is not enough — the dimagi workspace auto-joins
    every dimagi.com address.

    This is a deliberately STRICTER variant of the one placement rule
    (`canopy_sessions.placement.may_place`, which `move_queued_turns` still asks):
    administering a box implies `may_place`, but an agent admin who does not
    administer the box may move the chat from the web and not from a Slack
    button, whose identity is a weaker principal than a browser session.
    """
    from apps.canopy_sessions import placement as session_placement
    from apps.harness import runners

    from . import status

    # A private conversation is not moved from Slack: its stranded turn could only be
    # re-asked by Slack sending into it (which it refuses), and a turn closed as lost
    # first would be lost for good. Its people move it from canopy.
    if sensitivity.is_sensitive(session):
        url = links.scoped_url_or_none(session.workspace_id, f"/sessions/{session.pk}") or ""
        where = f" Open it in canopy to run it elsewhere: {url}" if url else " Open it in canopy."
        return Outcome(PRIVATE, "This conversation is private, so canopy does not move it from "
                       f"Slack, and nothing was changed.{where}",
                       session=session, agent=session.agent, workspace_id=session.workspace_id)
    runner = session_placement.available_cloud_runner(session, user=user)
    if runner is None:
        return Outcome(NO_CLOUD, "No cloud runner is online to take this right now.", session=session)
    if not runners.can_administer_runner(user, runner):
        return Outcome(FORBIDDEN, (
            f"Only an admin of *{runner.name}* can send work to it. Its owner can add you "
            "from the runner's page in canopy."), session=session)
    closed, asked = _requeue_stranded(session, user, via)
    try:
        moved = session_placement.move_queued_turns(
            session=session, placement=str(runner.id), user=user,
            initiator=who.for_user(user, via=via, assurance=""),
        )
    except LookupError:
        return Outcome(STALE, "Nothing is waiting on this any more — it was already picked up.",
                       session=session)
    except (ValueError, RuntimeError) as e:
        return Outcome(MOVE_FAILED, f"Couldn't move it to *{runner.name}*: {e}", session=session)
    for t in closed:
        status.refresh(t)
    # A re-asked turn is new to the thread and needs its own line — which the
    # enqueue signal already posted, since `_requeue_stranded` asks again
    # through `send_message`.
    for t in moved:
        status.refresh(t)
    return Outcome(MOVED, f"Sent {len(moved)} waiting message(s) to *{runner.name}*.",
                   session=session, agent=session.agent, extra={"runner": runner, "moved": moved})


def _requeue_stranded(session: Session, user, via: str) -> tuple[list[Turn], list[Turn]]:
    """Turn work a dead runner is holding back into QUEUED work that can move.

    `move_queued_turns` moves queued turns, and refuses while one is executing
    — right for a live box mid-thought, wrong for a laptop that closed with the
    turn in hand, which can never finish it or let go of it. So:

    * an executing turn whose runner is gone is closed as LOST (what the lease
      sweep does anyway, up to 15 minutes later), and
    * a LOST turn that is still the conversation's last word

    are each re-asked as a fresh queued turn with the same words. Returns
    (closed, re-asked), so both sets of status lines can be brought up to date.
    A turn on a runner
    that is still there is left alone, and the move then refuses as before.
    """
    from apps.harness import routing
    from apps.harness.turn_close import close_turn

    from . import status

    closed: list[Turn] = []
    for turn in (Turn.objects.select_related("claimed_by")
                 .filter(chat_session=session, status__in=list(routing.EXECUTING))):
        if not status.runner_gone(turn):
            continue
        # What the lease sweep would do, minus the debugger: the words are asked
        # again below on a live box, so there is no failure to investigate.
        # Riders are left to the loop (each is a turn of this session too).
        if close_turn(turn, Turn.LOST, from_states=routing.EXECUTING,
                      event={"reason": "runner_offline_moved"}, riders=False,
                      drill_summary="runner lost the turn (moved off an offline runner)",
                      auto_debug=False):
            closed.append(turn)
    if not closed:
        last = Turn.objects.filter(chat_session=session).order_by("-created_at").first()
        if last is not None and status.movable_lost(last):
            closed.append(last)
    asked: list[Turn] = []
    for turn in closed:
        initiator, held = repeat.again(turn, as_=who.for_user(user, via=via, assurance=""))
        _msg, again = send_paths.send_from(
            "slack", session=session, text=turn.prompt, user=user, runner_requirements=(),
            chat_surface=False,
            # Idempotent per lost turn: a double click re-asks once.
            client_id=f"requeue:{turn.pk}", origin=turn.origin,
            initiator=initiator, origin_ref=held or None,
            # The re-ask comes FROM the lost turn whose words it repeats.
            parent={"turn": turn},
        )
        asked.append(again)
    return closed, asked


def route_from_click(installation: SlackInstallation, *, slack_user_id: str, channel_id: str,
                     action: dict) -> Outcome:
    """The **Run on <cloud>** button on a status line."""
    import json

    try:
        value = json.loads(action.get("value") or "{}")
    except ValueError:
        value = {}
    session = _slack_session(installation, value.get("s"), channel_id)
    if session is None:
        return Outcome(STALE, "That conversation is no longer here.")
    principal, refusal = resolve_principal(installation, slack_user_id, session.workspace_id, agent=session.agent)
    if refusal is not None:
        return refusal
    if principal.user is None:
        return Outcome(FORBIDDEN, "Only a canopy member who administers the cloud runner can do that.")
    return _move_to_cloud(session, principal.user, via=f"slack:{installation.team_id}")


def route_mine_to_cloud(installation: SlackInstallation, slack_user_id: str) -> Outcome:
    """`/canopy cloud` — "anything of mine stuck behind an offline runner, run
    it on the cloud". Only the caller's own queued conversation turns, only the
    ones no live runner is about to take, and only onto a box they administer."""
    from apps.harness import claim_reach

    user, _assurance, _info = slack_user(installation, slack_user_id)
    mine = [ws for ws in installation.workspace_ids() if user is not None and wsvc.is_member(user, ws)]
    if not mine:
        return Outcome(FORBIDDEN, "Only a canopy member who administers the cloud runner can do that.")
    principal = Principal(user=user)
    queued = (Turn.objects.filter(status=Turn.QUEUED, enqueued_by=principal.user,
                                  chat_session__workspace_id__in=mine)
              .select_related("chat_session").order_by("created_at"))
    stuck: dict = {}
    for turn in queued:
        if turn.chat_session_id not in stuck and claim_reach.turn_reach(turn).kind != claim_reach.LIVE:
            stuck[turn.chat_session_id] = turn.chat_session
    if not stuck:
        return Outcome(NOTHING_QUEUED, "Nothing of yours is waiting on an offline runner.")
    results = [(s, _move_to_cloud(s, principal.user, via=f"slack:{installation.team_id}"))
               for s in stuck.values()]
    lines = []
    for s, outcome in results:
        name = s.agent.slug if s.agent_id else (s.title or "a conversation")
        lines.append(f"• `{name}` — {outcome.message}")
    ok = any(o.status == MOVED for _s, o in results)
    return Outcome(MOVED if ok else results[0][1].status, "\n".join(lines))


def _answer_if_waiting(session: Session, agent: Agent | None, reply: str) -> Outcome | None:
    """If the agent is blocked on a question, treat the reply as the answer.

    Returns None when there is no answerable question, and the message is then
    an ordinary send. While there IS one, a reply that is not an answer is NOT
    sent to the agent — the dialog is drawn where the prompt would be, so the
    message would bounce, and canopy-web refuses the same send for the same
    reason. Saying how to answer beats a message that silently goes nowhere.
    """
    from apps.canopy_sessions.serializers import pending_menu

    from . import menus

    menu = pending_menu(session)
    if not menus.answerable(menu):
        return None
    choice = menus.parse_answer(reply, menu)
    if choice is None:
        who = f"`{agent.slug}`" if agent is not None else "This session"
        return Outcome(NOT_AN_ANSWER, (
            f"{who} is waiting on its question above — reply with the option number, "
            "or `cancel`."), session=session, agent=agent)
    if choice == menus.CANCEL:
        result = session_control.answer_menu(session=session, option=None)
        said = "Dismissed the question."
    else:
        result = session_control.answer_menu(session=session, option=choice[0][0], selections=choice)
        said = f"Answered: {menus.describe(choice, menu)}"
    if result != "sent":
        return Outcome(ANSWER_UNDELIVERABLE, (
            "Couldn't deliver that answer — the runner holding this session is offline. "
            "It will need answering once it is back."), session=session, agent=agent)
    return Outcome(ANSWERED, said, session=session, agent=agent)


def answer_from_click(installation: SlackInstallation, *, slack_user_id: str, channel_id: str,
                      message_ts: str, action: dict, state: dict) -> Outcome:
    """A button press (or Submit) on a question post -> the answer, or why not.

    Everything the click names is re-checked against what is true NOW, because
    a question post can outlive its question by hours: the session must be this
    workspace's and this channel's Slack session, and the dialog it is blocked
    on must still be the one the buttons were drawn for (content key). A stale
    click answers nothing — pressing a number at whatever the agent shows now
    is precisely the failure the phone path spent an incident removing.
    """
    import json

    from apps.canopy_sessions.serializers import pending_menu

    from . import menus
    from .models import SlackMenuPost

    try:
        value = json.loads(action.get("value") or "{}")
    except ValueError:
        value = {}
    session = (tenant_sessions(installation).select_related("agent")
               .filter(pk=value.get("s"),
                       metadata__slack_team=installation.team_id,
                       metadata__slack_channel=channel_id)
               .first()) if value.get("s") else None
    post = SlackMenuPost.objects.filter(session=session, slack_ts=message_ts).first() if session else None
    menu = pending_menu(session) if session else None
    if session is None or not menus.answerable(menu) or menus.content_key(menu) != value.get("k"):
        if post is not None:
            _resolve_post(installation, post, ":heavy_minus_sign: This question is no longer open.")
        return Outcome(STALE, "That question is no longer open.")

    _principal, refusal = resolve_principal(installation, slack_user_id, session.workspace_id, agent=session.agent)
    if refusal is not None:
        return refusal

    action_id = str(action.get("action_id") or "")
    if action_id == menus.DISMISS:
        choice = menus.CANCEL
    elif action_id.startswith(menus.PICK):
        choice = value.get("sel")
    else:
        choice = menus.selections_from_state(state, menu)
    if choice != menus.CANCEL and not menus.valid(choice, menu):
        return Outcome(NOT_AN_ANSWER, "Pick an option for each question, then press Submit.",
                       session=session, agent=session.agent)

    if choice == menus.CANCEL:
        result = session_control.answer_menu(session=session, option=None)
        said = f":heavy_minus_sign: Dismissed by <@{slack_user_id}>"
    else:
        result = session_control.answer_menu(session=session, option=choice[0][0], selections=choice)
        said = f":white_check_mark: Answered by <@{slack_user_id}>: {menus.describe(choice, menu)}"
    if result != "sent":
        return Outcome(ANSWER_UNDELIVERABLE, (
            "Couldn't deliver that answer — the runner holding this session is offline."),
            session=session, agent=session.agent)
    if post is not None:
        _resolve_post(installation, post, said)
    return Outcome(ANSWERED, said, session=session, agent=session.agent)


def _resolve_post(installation: SlackInstallation, post, outcome: str) -> None:
    """Rewrite a question post without its buttons, so it cannot be pressed again."""
    from . import menus

    post.resolved = True
    post.save(update_fields=["resolved"])
    try:
        client.update_message(installation.bot_token, channel=post.channel_id, ts=post.slack_ts,
                              text=outcome, blocks=menus.resolved_blocks(post.question, outcome))
    except Exception:  # noqa: BLE001 — the answer landed; a stale-looking post is cosmetic
        logger.exception("could not rewrite a Slack question post")
