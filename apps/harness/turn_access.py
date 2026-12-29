"""Who may read a turn's LOG — its prompt, ledger, raw transcript, caller context.

A turn's existence and status are the interaction tier: any member sees that
the agent ran, when, for which origin, and how it ended, because that is what
"the board" is. Its CONTENT is a log, and a log is the workspace admin's
(`permissions.LOGS_READ`) — not every member, viewers included: a turn's prompt,
transcript and the caller's contact profile, on an agent that answers outside
contacts, are other people's correspondence.

Content is readable by:

* whoever started it (the initiator, or the person who enqueued it);
* the agent's admins (`Agent.is_admin`: its owner, a workspace owner, an
  explicit grant) and the agent's own login — the people operating it;
* the human whose runner claimed it (they ran it on their box);
* a workspace admin or owner (`LOGS_READ`);
* for a chat turn, anyone who may read that chat (`canopy_sessions.access`) —
  and ONLY them: a chat is private to its people, which no role overrides;
* for a DIRECT turn (`ORIGIN_LOCAL`) its person included in coaching, a coach that may
  read that person now (`_coach_reads_direct_turn`); never one not included.

A turn raised from a task in a PERSONAL project is read only by that project's readers
(`agents.services.may_read_project`): none of the people above reach past it, because
its prompt carries the project. This is not the sensitivity mechanism, which is about
what a runner may keep and would ground the turn on sensitive-data boxes; and it covers
the turn's log here, not a session the turn ran in (`canopy_sessions.access` decides that).

A request held to a reach (`access.reach_of`) reads only turns inside it, whichever of these it
would otherwise pass (`access.turn_in_reach`), and a turn naming its chat only in `origin_ref` is
that chat's for it. For everyone else such a turn is still judged by the legs above.

A person's chat WITH an agent is listed to that agent's own login (`is_agents_own_chat`): it is
the other party to the conversation, so it sees THAT each turn ran, never its words through
these routes. The chat ACL still keeps it out of the conversation, and it recalls what the
person said through the people API (`people_api.list_person_conversations`); the blanked row
says so (`content_hidden_reason`), and the content routes answer 403 with that reason.

A SENSITIVE turn's content is nobody's through these routes (`harness.sensitivity`):
its words belong to its conversation, which its own people read on the chat page,
and every route here is a log a review or another AI could read.

Every route asks `can_read_turn_content`: the REST detail routes, the list
redaction, the unclaimable report, and the live turn socket.
"""
from __future__ import annotations

from apps.workspaces import permissions as perms

from . import sensitivity, whose_machine

#: Fields blanked on a turn whose content the caller may not read. `provenance`
#: too: which token (by its label), user agent and request id made a turn is a
#: log, so it is read by the same people as the prompt.
REDACTED_FIELDS = {"prompt": "", "origin_ref": {}, "result_note": "", "share_token": "",
                   "provenance": {}}
#: Blanked as well on a hidden turn of a personal project: a report is the board's
#: everywhere else, and here it is the project's words.
PERSONAL_REDACTED_FIELDS = {"report_title": "", "report_summary": "", "session_slug": "", "task_ext_ids": [],
                            "work_product_urls": []}



def _personal_project(turn, memo: dict):
    """The personal project `turn` was raised from, or None."""
    if not turn.raised_from_task_id:
        return None
    key = ("personal", turn.raised_from_task_id)
    if key not in memo:
        task = turn.raised_from_task
        memo[key] = task.project if task.project_id and task.project.is_personal else None
    return memo[key]


def on_personal_project(turn) -> bool:
    """Was `turn` raised from a task in a personal project?"""
    return _personal_project(turn, {}) is not None


def can_read_turn_content(user, turn, _memo: dict | None = None) -> bool:
    """`_memo` caches the per-workspace and per-agent answers across a list, so
    redacting a page of turns costs a query per agent, not several per row."""
    if sensitivity.is_sensitive(turn):
        return False
    return can_read_turn_log(user, turn, _memo)


def can_read_caller_context(user, turn) -> bool:
    """Who may read a turn's caller envelope: whoever may read its content, and the agent
    itself, from the login canopy-web issued for THIS turn while it runs (never another
    turn, a finished one, a stored token, or a sensitive conversation's). The envelope is
    the document the runner already put in that agent's hands at the claim (who asked,
    verified, role, permissions, turn_mode, what canopy knows of the asker) — no prompt,
    no transcript — and an agent's own login cannot read a person's chat, so without this
    the mid-turn re-read `who_is_asking` documents could never answer there."""
    return can_read_turn_content(user, turn) or is_own_running_turn(user, turn)


def is_own_running_turn(user, turn) -> bool:
    """`user` is the agent's own login, making this request with the per-turn login
    canopy-web issued for `turn`, which is running now, and it is not sensitive."""
    if sensitivity.is_sensitive(turn):
        return False
    from . import turn_asker  # noqa: PLC0415 — as the lazy imports beside it in this package

    running = turn_asker.serving_turn(user)
    return running is not None and running.pk == turn.pk


#: Why the agent's own login sees its chat turns only blanked, and where it reads them.
OWN_CHAT_REASON = ("this turn is a person's private chat with this agent: the agent's own login "
                   "sees that it ran, but its words are not served by the turn log routes. Read "
                   "what the person said with GET /api/people/{person_id}/conversations/?agent=<slug> "
                   "(MCP list_person_conversations), the agent's recall of its own conversations")


def is_agents_own_chat(user, turn) -> bool:
    """`turn` is in a chat with an agent whose own login `user` is, inside the reach the request
    is held to (if any). Existence only: it widens no read of the words."""
    if not (turn.chat_session_id and getattr(user, "is_authenticated", False)):
        return False
    agent = turn.chat_session.agent
    if agent is None or agent.user_id is None or agent.user_id != user.pk:
        return False
    from apps.canopy_sessions import access as session_access  # noqa: PLC0415 — sessions import the harness

    return session_access.turn_in_reach(user, turn)


def refusal_reason(request, turn) -> str:
    """Why this caller may not read this turn's content, and who could — for a 403 body.
    Names roles, never people or content."""
    user = request.user
    if is_agents_own_chat(user, turn):
        return OWN_CHAT_REASON
    if sensitivity.is_sensitive(turn) and can_read_turn_log(user, turn):
        return ("this turn's content is sensitive: its words belong to its own conversation, "
                "and no log route (including an admin's) serves them")
    return ("a turn's content is a log: it is read by whoever started it (for a scheduled turn, the person "
            "who set the schedule up, not whoever pressed Run now), the agent's owner or admins, the owner of the "
            "runner that ran it, or a workspace admin (logs.read) - your role in this workspace does not include "
            f"that{_through_its_session(request, turn)}")


def _through_its_session(request, turn) -> str:
    """The way that works for whoever may open the session `turn` ran in (an agent whose managed child it is):
    the session ACL already serves them the conversation. "" for anyone else, naming no session."""
    session = turn.canopy_session if turn.canopy_session_id else None
    if session is None or sensitivity.is_sensitive(turn) or sensitivity.is_sensitive(session):
        return ""
    from apps.canopy_sessions.api import readable_sessions  # noqa: PLC0415 — sessions import the harness

    # The rule of the route it names, asked of this request: a host site reaches its own agents' sessions only.
    if not readable_sessions(request).filter(pk=session.pk).exists():
        return ""
    return (f". You may read the session it ran in, which holds the same conversation: "
            f"GET /api/canopy-sessions/{session.pk} (MCP canopy_sessions_get_session)")


def _coach_reads_direct_turn(user, turn, memo: dict) -> bool:
    """The coaching leg for a DIRECT turn its person included in coaching, and nothing wider
    (`canopy_sessions.access.coach_readable_direct_turns`: a live `CoachingInclusion`, the person among
    the coach's `review_grantors`, the agent's workspace in `coach_scope`, their consent allowing it,
    never sensitive). It is the one leg that reads past a reach, and only for that: a coaching turn
    dispatched `reads_for` that person reads the direct turns they included, and no one else's. Every
    other leg below is unchanged. A caller who coaches nothing pays one query per list (`memo`)."""
    from apps.canopy_sessions import access as session_access  # noqa: PLC0415 — sessions import the harness

    key = ("coach-scope",)
    if key not in memo:
        memo[key] = bool(session_access.coach_scope(user))
    return memo[key] and session_access.coach_reads_direct_turn(user, turn)


def can_read_turn_log(user, turn, _memo: dict | None = None) -> bool:
    """Who may read a turn's LOG — the people listed above — whether or not the turn
    is sensitive. Ask it only where what is served holds no words: a sensitive
    turn's stored ledger is metadata (`sensitivity.redact_payload`), so its people
    can still see what the turn did, when, with which tools, and how it ended."""
    if not getattr(user, "is_authenticated", False):
        return False
    memo = _memo if _memo is not None else {}
    from apps.canopy_sessions import access as session_access  # noqa: PLC0415 — sessions import the harness

    if turn.origin == turn.ORIGIN_LOCAL and _coach_reads_direct_turn(user, turn, memo):
        return True
    # A request held to a reach (a caller token, a turn scoped to one grantor): none of the legs
    # below are its to use outside that reach, whoever it reads as, a project's reader included.
    held = session_access.reach_of(user) is not None
    if held and not session_access.turn_in_reach(user, turn):
        return False
    project = _personal_project(turn, memo)
    if project is not None:
        from apps.agents.services import may_read_project  # noqa: PLC0415 — agents imports this package

        return may_read_project(user, project)
    if held:
        named = session_access.turn_conversation(turn)
        if named is not None:
            return session_access.can_read(user, named)
    if turn.chat_session_id:
        key = ("chat", turn.chat_session_id)
        if key not in memo:
            memo[key] = session_access.can_read(user, turn.chat_session)
        return memo[key]
    if user.pk in (turn.initiator_user_id, turn.enqueued_by_id):
        return True
    if turn.claimed_by_id is not None:
        key = ("box", turn.claimed_by_id)
        if key not in memo:
            memo[key] = turn.claimed_by.owner_id == user.pk
        if memo[key]:
            return True
    ws = turn.tenant_slug
    if ws:
        key = ("logs", ws)
        if key not in memo:
            memo[key] = perms.can(user, ws, perms.LOGS_READ)
        if memo[key]:
            return True
    if turn.agent_id:
        key = ("agent", turn.agent_id)
        if key not in memo:
            agent = turn.agent
            memo[key] = agent.is_own_login(user) or agent.is_admin(user)
        return memo[key]
    return False


def redact(turns, user):
    """Blank the content of every turn in `turns` the user may not read, in
    memory only, and mark it (`content_hidden`) so a page can say why rather
    than show an empty prompt. Returns the same iterable for chaining."""
    memo: dict = {}
    # A page of turns reads their personal projects once, not per row.
    task_ids = {t.raised_from_task_id for t in turns if t.raised_from_task_id}
    if task_ids:
        from apps.agents.models import AgentTask  # noqa: PLC0415 — agents imports this package

        memo.update({("personal", t.pk): (t.project if t.project_id and t.project.is_personal else None)
                     for t in AgentTask.objects.filter(pk__in=task_ids).select_related("project__agent")})
    # Every chat turn's answer in ONE query, through the same chat ACL
    # `can_read_turn_content` asks per row. Per row it costs a session load and a
    # read check each — ~3 queries a turn, thousands for one page.
    chat_ids = {t.chat_session_id for t in turns if t.chat_session_id}
    if chat_ids and getattr(user, "is_authenticated", False):
        from apps.canopy_sessions import access as session_access

        readable = session_access.readable_ids(user, chat_ids)
        for sid in chat_ids:
            memo[("chat", sid)] = sid in readable
    for t in turns:
        # Whose machine claimed it: its owner's and the workspace's operators' to know
        # (`whose_machine`), whether or not its content is readable.
        t.whose_machine_hidden = bool(t.claimed_by_id) and not whose_machine.sees_whose(
            user, t.tenant_slug, t.claimed_by)
        t.content_hidden_reason = ""
        if can_read_turn_content(user, t, memo):
            t.content_hidden = False
            continue
        if is_agents_own_chat(user, t):
            t.content_hidden_reason = OWN_CHAT_REASON
        for field, empty in REDACTED_FIELDS.items():
            setattr(t, field, type(empty)())
        if _personal_project(t, memo) is not None:
            for field, empty in PERSONAL_REDACTED_FIELDS.items():
                setattr(t, field, type(empty)())
            t.raised_from_task = None  # its alias is the agent's name for the work
        t.content_hidden = True
    return turns
