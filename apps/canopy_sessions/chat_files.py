"""The files a READ-MODE turn's agent may open and search: those its asker sent in this very chat.

A turn in read mode reads its agent's repo and nothing else on the box, so files sent with it are named and withheld.
`may_open_files` is the one decision that a turn gets more: the files, and canopy's one search over them
(`read_mode.SEARCH_RULE`), which its Turn Context adds to canopy's default read profile for that turn alone. The
envelope, the caller token and the claim all read that profile, so none can say something else. It is given only when:

* the runner that claimed the turn reports, for the CLI the turn runs on, a guard of at least `GUARD_VERSION`; and
* a signed-in member of the agent's workspace typed the message themselves, in canopy's own chat: not an outside
  contact, email, Slack, a token, a dispatch, a schedule, words canopy or an agent wrote for them, or a host site.

Any other turn has exactly the profile it would have without this module. An agent's own read mode replaces canopy's
default whole and is never added to: such a turn opens its files only if an admin put that exact line in it.

`may_open` says which files: ones that went out with a message of that kind, in this conversation, from this same
person, who uploaded them. The claim lists them (`ClaimedTurnOut.chat_files`); the runner puts them in a folder of
that turn's own, readable by it alone and deleted when it ends (`runner/canopy_runner/canopy_runner/chat_files.py`).
"""
from __future__ import annotations

import uuid

from apps.agents import read_mode
from apps.harness import clis
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.workspaces import services as wsvc

#: The oldest `profile_guard` (canopy `PROFILE_ENFORCEMENT_VERSION`, reported as `profiles`) given the search line.
GUARD_VERSION = 5
#: The newest files sent in earlier messages that a turn also gets: each read-mode turn starts afresh, with nothing of
#: the last one's folder, so "and the second sheet?" would otherwise ask about a file the agent no longer has.
EARLIER_FILES = 10
#: How many of the person's earlier messages with files are looked through for them.
_EARLIER_TURNS = 30


def _typed_in_canopys_chat(turn) -> bool:
    return (turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT and turn.initiator_kind == who.USER
            and turn.initiator_user_id is not None and turn.initiator_via == "chat"
            and turn.initiator_assurance == who.SESSION and who.written_by(turn) is None)


def _guard_reads_the_line(turn) -> bool:
    runner = turn.claimed_by
    if runner is None:
        return False
    report = clis.reported(runner).get(turn.cli or clis.CLAUDE_CODE)
    return report is not None and report.profiles >= GUARD_VERSION


def may_open_files(turn, agent) -> bool:
    """Whether `turn`, if it runs in read mode, may open and search its chat's files (this module's docstring)."""
    from apps.agents import published_profiles  # noqa: PLC0415 — it imports the sessions app
    from apps.harness import sensitivity  # noqa: PLC0415 — it imports the sessions app

    session = turn.chat_session
    if session is None or agent is None or not read_mode.is_read_mode(turn.capability):
        return False
    if not _typed_in_canopys_chat(turn) or published_profiles.session_site(session):
        return False
    if not _guard_reads_the_line(turn) or not wsvc.is_member(turn.initiator_user, agent.workspace_id):
        return False
    return not sensitivity.any_sensitive(session, turn)     # its files have their own way (`private_attachments`)


def _sent_ids(turn) -> list[str]:
    """The files `turn` names, by id. One that is not written as an id is left out, so it stays withheld."""
    refs = turn.origin_ref.get("attachments") if isinstance(turn.origin_ref, dict) else None
    return [r["id"] for r in (refs if isinstance(refs, list) else []) if isinstance(r, dict) and _is_id(r.get("id"))]


def _is_id(value) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def may_open(turn) -> list[dict]:
    """The files `turn`'s agent may open: `{"id", "filename", "earlier"}`, this message's first and in its order, then
    the newest `EARLIER_FILES` the same person sent in earlier messages of this chat."""
    from apps.harness.caller_context import turn_context_of  # noqa: PLC0415 — it imports the sessions app

    from .models import Attachment

    if not read_mode.is_read_mode(turn.capability):
        return []                          # nearly every claim: nothing more to ask
    context = turn_context_of(turn, turn.acting_agent)
    if context.profile is None or not context.profile.opens_chat_files:
        return []
    mine = _sent_ids(turn)
    earlier: list[str] = []
    before = Turn.objects.filter(
        chat_session_id=turn.chat_session_id, initiator_user_id=turn.initiator_user_id,
        origin=Turn.ORIGIN_CANOPY_WEB_CHAT, origin_ref__has_key="attachments", created_at__lt=turn.created_at,
    ).order_by("-created_at")[:_EARLIER_TURNS]
    for t in before:
        if _typed_in_canopys_chat(t):
            earlier += reversed([i for i in _sent_ids(t) if i not in mine and i not in earlier])
    rows = {str(a.pk): a for a in Attachment.objects.filter(
        pk__in=[*mine, *earlier], session_id=turn.chat_session_id, uploaded_by_id=turn.initiator_user_id,
        sent_at__isnull=False, sensitive=False).exclude(storage_key="")}
    return [{"id": i, "filename": rows[i].filename, "earlier": old}
            for ids, old in ((mine, False), ([i for i in earlier if i in rows][:EARLIER_FILES], True))
            for i in ids if i in rows]
