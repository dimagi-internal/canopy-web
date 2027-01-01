"""Mint and resolve CallerTokens — see `models.CallerToken` for why they exist."""
from __future__ import annotations

import datetime as dt
import fnmatch
import re
import secrets
from dataclasses import dataclass, field

from django.db.models import Q
from django.utils import timezone

from apps.agents import sensitive_data
from apps.common.token_hash import hash_token

from . import sensitivity
from .models import CallerToken, Turn
from .session_ownership import MANAGED

PREFIX = "cct_"
#: A conversation's token outlives turns but not forever.
LIFETIME = dt.timedelta(days=7)
#: A finished turn's session may still be settling (the reply streaming back).
AFTER_FINISH = dt.timedelta(minutes=10)
#: A LAPTOP runner finishes a turn the moment emdash has the session
#: (runner execute.py: `finish(note="created session '<task>'")`), seconds after it
#: starts; the work then runs for as long as it takes in that session, which reads
#: canopy with this token (`~/.canopy/scoped/task/<task>.token`). So that turn's
#: `finished_at` is the session's START, and AFTER_FINISH from it would void the
#: token minutes into the work. A cloud runner finishes when the work does and
#: never writes this note.
_HANDED_TO_SESSION = re.compile(r"^created session '[^']+'")
#: How a laptop turn ends while its session works on: its reply came back (DONE), or its
#: runner missed heartbeats (LOST). A stopped or failed turn holds nothing.
_SESSION_WORKS_ON = frozenset({Turn.DONE, Turn.LOST})
#: The MCP server name as Claude Code mounts it — `mcp__<mount>canopy-web__<tool>`.
_SERVER = "canopy-web__"


def _hash(raw: str) -> str:
    return hash_token(raw)


def mint(turn: Turn, *, scoped: bool = False) -> str:
    """A token for this turn's conversation. Returned once, never stored raw.

    `scoped` is the full-profile variant (`is_caller_scoped`): no confined profile to
    confine it to, so it lists every tool but still runs each as the asker."""
    raw = PREFIX + secrets.token_urlsafe(32)
    CallerToken.objects.create(token_hash=_hash(raw), turn=turn, chat_session_id=turn.chat_session_id,
                               scoped=scoped, expires_at=timezone.now() + LIFETIME)
    return raw


#: Who holds the agent's whole profile AND may read as the runner's owner would:
#: the people operating it, and canopy itself. Everyone else a `full` decision
#: reaches (an editor line on the access list) is a CALLER, and their session
#: reads canopy as themselves.
_OPERATORS = frozenset({"owner", "admin", "system"})


def _project_repo(turn: Turn) -> str:
    """The repo an agentless turn drives — a project dispatch's own, or a project
    chat's (its session's) — else "" (an agent's turn, or a chat with neither)."""
    if turn.acting_agent is not None:
        return ""
    if turn.project:
        return turn.project
    cs = turn.chat_session if turn.chat_session_id else None
    return cs.project if cs is not None else ""


def _project_asker(turn: Turn):
    """The person a PROJECT turn acts as on canopy: its verified, active human
    initiator — else None (a schedule, a drill, a contact, anyone unproven).

    A project has no agent to act as, so its session acts as whoever asked,
    exactly as a colleague's full turn does: what they can see is what it can see
    (access-confinement-and-act-as.md → "Projects run as the person who asked")."""
    from .caller_context import is_verified

    if not _project_repo(turn) or not turn.initiator_user_id:
        return None
    user = turn.initiator_user
    if not user.is_active or not is_verified(turn):
        return None
    return user


def is_caller_scoped(turn: Turn) -> bool:
    """Whether this FULL-profile turn must reach canopy's MCP as its asker.

    A confined turn gets a caller token; an editor's full turn needs one too, or
    its session would use the runner's PAT — and read across sessions as the
    runner's owner. A turn with no agent (a project
    turn or project chat) has no agent to act as, so it acts as its verified
    asker (`_project_asker`); with no such person it gets no token at all."""
    from apps.agents import turn_context

    if turn.capability:
        return False            # confined: has its own token
    agent = turn.acting_agent
    if agent is None:
        return _project_asker(turn) is not None
    d = turn_context.for_turn(turn, agent)
    return d.access == turn_context.FULL and d.basis not in _OPERATORS


@dataclass
class Grant:
    """What a caller token lets a session do on canopy's MCP, right now."""

    turn: Turn
    user: object | None          # the asker when they are a canopy user; None for a contact
    tool_globs: list[str] = field(default_factory=list)
    #: A scoped token (full profile): every tool exists, each run as the asker.
    all_tools: bool = False
    turn_ids: set[str] = field(default_factory=set)
    #: The CallerToken row, for provenance (which credential created a turn).
    token_id: int | None = None
    #: The turn holds a host's sensitive data (`_sensitive_grant`).
    sensitive: bool = False
    #: A full-profile token for an AGENT's turn asked by someone who is not its owner,
    #: an admin or canopy: it READS as the asker and never writes — they granted the
    #: agent no act-as-you permission (`mcp.turn_scope`). A repo chat's token is not:
    #: a repo chat is the person's own tool, not an agent acting for them.
    read_only: bool = False
    #: The turn holds an agent task, so a read-only token may also submit that task's result: it is the agent's own
    #: answer, not an act as the asker (`agent_tasks.api` holds it to that one task).
    agent_task: bool = False
    #: The turn works a managed child for the agent managing it, so a read-only token may also report
    #: that child's outcome to its parent (`_works_for_its_manager`; `mcp.turn_scope` holds it to its own turns).
    managed_child: bool = False

    def allows_tool(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, g) for g in self.tool_globs)


def canopy_tool_globs(entry: dict | None) -> list[str]:
    """The canopy MCP tools a profile lists, as globs over canopy's own tool
    names: `mcp__*canopy-web__who_is_asking` → `who_is_asking`."""
    out = []
    for pattern in (entry or {}).get("tools") or []:
        if _SERVER in pattern:
            out.append(pattern.split(_SERVER, 1)[1])
    return out


def resolve(raw: str) -> Grant | None:
    """The grant behind a raw token, or None. Fails closed on anything odd."""
    if not raw or not raw.startswith(PREFIX):
        return None
    return _resolve_row(CallerToken.objects.select_related("turn", "chat_session")
                        .filter(token_hash=_hash(raw)).first())


def reading_run(user, credential: dict | None) -> Turn | None:
    """The whole-agent run `user`'s request is made INSIDE when that run reaches canopy as its asker: `credential` is
    the caller token canopy-web issued it, resolved again now, and its turn is running, not confined, not sensitive
    and an agent's its asker may still use whole. None otherwise. The token only reads (`Grant.read_only`), so whatever is given on this answer
    must be a read. The agent's own login has `turn_asker.serving_turn`."""
    from apps.agents import turn_context  # noqa: PLC0415 — cycle: turn_context -> harness -> this
    from apps.tokens import kinds  # noqa: PLC0415 — tokens.middleware imports this module

    from .routing import EXECUTING  # noqa: PLC0415 — routing imports the models this module is imported beside

    cred = credential or {}
    if user is None or kinds.kind_of(cred) is not kinds.KINDS[kinds.CALLER_TOKEN] or cred.get("id") is None:
        return None
    grant = _resolve_row(CallerToken.objects.select_related("turn", "chat_session").filter(pk=cred["id"]).first())
    if grant is None or not grant.read_only or grant.sensitive or grant.user is None or grant.user.pk != user.pk:
        return None
    turn = grant.turn
    if turn.status not in EXECUTING and not _handed_to_session(turn):
        return None
    # Asked again now: someone taken off the agent's access list mid-run has no more reads.
    return turn if turn_context.for_turn(turn, turn.acting_agent).access == turn_context.FULL else None


def rest_refusal(raw: str) -> str:
    """Why REST refuses this token (`tokens.middleware`), as one clause: the cause that
    applied, so whoever holds it knows whether another turn, or MCP, would help."""
    tok = CallerToken.objects.select_related("turn", "chat_session").filter(token_hash=_hash(raw or "")).first()
    grant, why = _judge(tok)
    if grant is None:
        return why
    if grant.sensitive or not grant.all_tools:
        return "its turn is confined (use MCP)"
    return "its turn was not asked by a canopy user"


def _resolve_row(tok: CallerToken | None) -> Grant | None:
    return _judge(tok)[0]


def _judge(tok: CallerToken | None) -> tuple[Grant | None, str]:
    """The grant behind a token row and "", or None and why there is none."""
    from apps.agents.published_profiles import profile

    now = timezone.now()
    if tok is None:
        return None, "canopy did not issue it"
    if tok.expires_at <= now:
        return None, "it expired"
    if tok.chat_session_id:
        turns = Turn.objects.filter(chat_session_id=tok.chat_session_id)
        current = turns.select_related("agent", "chat_session__agent", "initiator_user") \
                       .order_by("-created_at").first()
        turn_ids = {str(t) for t in turns.values_list("pk", flat=True)}
    else:
        current, turn_ids = tok.turn, {str(tok.turn_id)}
    if current is None:
        return None, "its conversation has no turn"
    if not current.capability and not tok.scoped:
        # A confined session's conversation should only ever hold confined turns;
        # if the current one is not, this token stands for nothing. (A SCOPED
        # token is the full-profile kind: a full turn is exactly what it serves.)
        return None, "it is a confined turn's, and its conversation's current turn is not confined"
    if current.status in Turn.TERMINAL and current.finished_at and \
            current.finished_at < now - AFTER_FINISH and not _handed_to_session(current) \
            and not (tok.scoped and _session_works_on(current)):
        return None, ("its turn ended, and no live laptop session of that turn is still at work "
                      "(a new message in the conversation starts a new turn)")
    if not current.capability and sensitivity.is_sensitive(current):
        return None, "its turn is sensitive"    # it runs confined, or its token is nothing
    agent = current.acting_agent
    if agent is None:
        # A project's session acts as its CURRENT asker, re-checked on every call
        # (a later turn in the chat by someone unverified stands for no one).
        user = _project_asker(current) if tok.scoped else None
        if user is None:
            return None, "its conversation no longer has a verified asker"
        return Grant(turn=current, user=user, all_tools=True, turn_ids=turn_ids, token_id=tok.pk), ""
    user = current.initiator_user if current.initiator_user_id else None
    if user is not None and not user.is_active:
        return None, "its asker's canopy account is not active"
    from . import turn_asker  # noqa: PLC0415 — cycle: turn_asker -> turn_agent_tokens -> services -> this

    if user is not None and turn_asker.limit_of(current) is not None and turn_asker.is_person(user):
        user = None     # held to one person: whoever moved it or asked for it again lends it no access of theirs
    if not current.capability:
        # Full profile: nothing to list, but still the asker's identity — never
        # the runner's — and only to read: an agent acting for someone else.
        return Grant(turn=current, user=user, all_tools=True, turn_ids=turn_ids, token_id=tok.pk,
                     read_only=True, agent_task=bool((current.origin_ref or {}).get("agent_task")),
                     managed_child=_works_for_its_manager(current, user)), ""
    globs = canopy_tool_globs(profile(agent, current.capability))
    if (current.origin_ref or {}).get("agent_task"):
        # The profile THIS turn runs in, which also reads and answers the task it holds (`with_agent_task`).
        from apps.agents import turn_context  # noqa: PLC0415 — cycle: turn_context -> harness -> this

        globs = canopy_tool_globs(turn_context.of_turn(current, agent).profile.as_envelope())
    if sensitivity.is_sensitive(current):
        grant = _sensitive_grant(current, agent, globs, user=user, turn_ids=turn_ids,
                                 token_id=tok.pk)
        return grant, "" if grant is not None else "its turn's profile no longer handles sensitive data"
    return Grant(turn=current, user=user, tool_globs=globs, turn_ids=turn_ids, token_id=tok.pk), ""


def _works_for_its_manager(turn: Turn, asker) -> bool:
    """Whether `turn` runs in a `managed` child session and was asked by the agent managing
    it. Only then is a report the managing agent's to send; a person's own turn in the
    child would report in THEIR name, which takes their act-as-you permission."""
    child = turn.home_session
    if asker is None or child is None or not child.parent_session_id or child.owner_agent_id is None:
        return False
    return child.ownership == MANAGED and child.owner_agent.user_id == asker.pk


def _handed_to_session(turn: Turn) -> bool:
    """The turn finished by starting a laptop session that is still doing its work: its
    token lives as long as the token itself (LIFETIME), not AFTER_FINISH past the start."""
    return turn.status == Turn.DONE and bool(_HANDED_TO_SESSION.match(turn.result_note or ""))


def _session_works_on(turn: Turn) -> bool:
    """Whether the laptop session this ended turn ran in is still live, on the runner that ran
    it, and still its asker's: the session's own background jobs wake it after the turn is over.
    The rule an agent's session login is held by (`turn_agent_tokens.live_session`), plus the
    asker: a token with no chat names its own turn's, so it ends once anyone else has
    started a later turn in that session. The token's own LIFETIME still bounds it."""
    from .turn_agent_tokens import live_conversation  # noqa: PLC0415 — cycle: canopy_sessions -> harness -> this

    if turn.status not in _SESSION_WORKS_ON:
        return False
    session = live_conversation(turn)
    if session is None:
        return False
    in_session = Q(chat_session=session) | Q(canopy_session=session)
    if turn.session_key:
        in_session |= Q(claimed_by_id=turn.claimed_by_id, session_key=turn.session_key)
    later = Turn.objects.filter(in_session, created_at__gt=turn.created_at)
    return not later.exclude(initiator_user_id=turn.initiator_user_id,
                             initiator_user_id__isnull=False).exists()


def _sensitive_grant(current: Turn, agent, globs: list[str], **kw) -> Grant | None:
    """A sensitive turn's grant: at most the canopy tools a `data: sensitive`
    profile may hold (`sensitive_data.SENSITIVE_CANOPY_TOOLS`, and its page's own
    actions), and only while
    its profile still says `data: sensitive`. Asked on every call, so an
    interface edited mid-turn — the switch turned off, a tool added — narrows the
    token at once rather than widening it: a sensitive turn never reaches a tool
    that would write its data somewhere else, whatever the interface says now."""
    if not sensitive_data.handles_sensitive(agent, current.capability):
        return None
    allowed = sorted(name for name in sensitive_data.SENSITIVE_CANOPY_TOOLS
                     if any(fnmatch.fnmatchcase(name, g) for g in globs))
    # The page's own actions, when the profile lists them (a host site always
    # does: `published_profiles.PAGE_TOOLS`) — never a wider glob than `page_*`, whatever it says.
    if any(fnmatch.fnmatchcase(sensitive_data.PAGE_TOOL_GLOB, g) for g in globs):
        allowed.append(sensitive_data.PAGE_TOOL_GLOB)
    return Grant(turn=current, tool_globs=allowed, sensitive=True, **kw)


#: A read-only caller token may still drive the asker's OWN open page: its actions run
#: in their browser tab, as them, and anything that commits there waits for their click
#: (canopy's own page actions only navigate and read — `selectSkill`, `showCommit`,
#: `setTimeline`, `reviewCloseCandidates`; closing a session is `propose_session_closes`,
#: which only shows them a review). So driving it acts within what they are watching.
PAGE_DRIVE_TOOLS = frozenset({"invoke_page_action", "read_page_state", "list_page_actions"})
#: The page's own declared actions, as MCP tools (`apps/mcp/page_tools.TOOL_PREFIX`).
PAGE_TOOL_PREFIX = "page_"
#: canopy's gateway to the page's site (`apps/mcp/tools/site.py`). A read-only scoped
#: session (an editor's turn) may call it: every call runs as the asker at the site,
#: under the act-as-you permission THEY granted from the page (their host grant), so it
#: is exactly the asker acting, never the agent acting for them.
SITE_GATEWAY_TOOLS = frozenset({"site_tools", "site_call", "site_read"})
_PAGE_INVOKE = re.compile(r"^/api/(w/[^/]+/)?canopy-sessions/[0-9a-f-]{36}/page-actions/invoke/?$")


def drives_the_page(method: str, path: str) -> bool:
    """Whether a REST write only drives the asker's open page (`PAGE_DRIVE_TOOLS`)."""
    return method.upper() == "POST" and bool(_PAGE_INVOKE.match(path))


#: The routes `canopy secret list` / `exec` read (`canopy_sessions/secrets_api.py`). They
#: are outside MCP, but the permission is the chat key beside the token, not the token.
_CHAT_SECRETS = re.compile(r"^/api/(w/[^/]+/)?session-secrets/key(/[A-Z][A-Z0-9_]{0,63})?/?$")


def reads_its_chat_secrets(grant: Grant, request) -> bool:
    """Whether this is a read of the secrets shared with the token's OWN chat: a chat-
    secret route, a GET, and a chat key that names the conversation the token is for.
    The value is still sealed to the machine running that chat, so this hands a
    session nothing its own chat key did not already name."""
    if request.method != "GET" or not _CHAT_SECRETS.match(request.path_info):
        return False
    from apps.canopy_sessions import chat_keys  # noqa: PLC0415 — only a chat-secret read pays for it

    keyed = chat_keys.from_request(request)
    return keyed is not None and keyed.pk == grant.turn.chat_session_id
