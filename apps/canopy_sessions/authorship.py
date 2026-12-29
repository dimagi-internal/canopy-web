"""Who said a line, carried THROUGH Claude's transcript.

The prompt reaches the agent EXACTLY as typed: the agent already learns who is asking
from canopy's `caller_context` hook (the caller envelope), which never touches the
prompt. Attribution is server-side (`transcript_ingest.persist_transcript_rows`
matches an unmarked user row to the earliest unlinked chat-send Turn with the same
text, in send order) — see that function's docstring.

`parse` reads the legacy marker line, `[canopy from="…" user=N turn=…]`, which rows
already recorded, and any transcript backfilled from older sessions, still carry.
The laptop runner types a prompt into emdash as ONE line, so the marker's trailing
`\n` may not survive and marker and body arrive glued together; `parse` therefore
accepts the marker at the very start of the text followed by an OPTIONAL `\n`.
Only the very start of the text counts, so a person or agent quoting the syntax
mid-message is never misattributed.
"""
from __future__ import annotations

import re

from apps.harness import initiator as who

_MARKER = re.compile(
    r'^\[canopy from="(?P<name>(?:[^"\\]|\\.)*)" '
    r'(?:user=(?P<user>\d+)|contact=(?P<contact>\d+)) '
    r'turn=(?P<turn>[0-9a-f]{32})\]\n?'
)


#: The note the runner appends to a prompt that carries attachments
#: (`canopy_runner.execute.prompt_with_attachments`). A transcript records what
#: was TYPED, so a person's message comes back with it attached — and, from the
#: laptop runner, without the line break before it. Anything comparing a
#: transcript row with the Turn.prompt it was sent from must drop it first.
_ATTACHMENT_NOTE = re.compile(
    r"The user attached the following files?\. Read (?:it|them) with the Read tool.*\Z", re.S)


def without_attachment_note(text: str) -> str:
    """`text` with the runner's trailing attachment note removed."""
    return _ATTACHMENT_NOTE.sub("", text or "")


#: What a runner adds, last, when the message names a file that never came with it
#: (`cloud_runner._files_not_sent`, `canopy_runner.execute.files_not_sent`).
_NO_FILE_NOTE = re.compile(
    r"\s*\[canopy\] No file came with this message for \[(?:Image|File) #\d+\][^\n]*"
    r"rather than answering as if you had seen it\.\s*\Z")


def without_no_file_note(text: str) -> str:
    """`text` without the runner's line about files that did not come."""
    return _NO_FILE_NOTE.sub("", text or "")


#: What the cloud runner adds under a message when code from before the chat's move arrives with
#: it (`cloud_runner._restore_late_clones`). Last, but for the attachment note.
_LATE_CLONES_OPENS = "[canopy] Code from before this chat moved computers has arrived: "
_LATE_CLONES_ENDS = "Nothing else in your folder changed."


def without_late_clones_note(text: str) -> str:
    """`text` without the runner's line about code that arrived late."""
    text = text or ""
    at = text.rfind(_LATE_CLONES_OPENS)
    end = text.find(_LATE_CLONES_ENDS, at) if at >= 0 else -1
    if end < 0:
        return text
    rest = text[end + len(_LATE_CLONES_ENDS):]
    if rest.strip() and not _ATTACHMENT_NOTE.match(rest.lstrip()):
        return text     # words after it: someone is quoting it
    return text[:at].rstrip() + rest


#: The line the cloud runner opens a message with when it delivers it INTO a running
#: turn (`cloud_runner._rider_prompt`): that turn's caller envelope names its own
#: asker, so the agent is told here who sent this one. It is the runner's, not the
#: person's: a comparison with the Turn.prompt, or a chat showing the line, drops it.
_RIDER_NOTE = re.compile(
    r"\A\[canopy\] A message from [^\n]*, sent into this conversation while you were "
    r"working\. Take it into account now:\s*")


def without_rider_note(text: str) -> str:
    """`text` without the runner's opening line on a message delivered mid-turn."""
    return _RIDER_NOTE.sub("", text or "", count=1)


def as_shown(text: str) -> str:
    """A person's line as the chat shows it: without what the runner told the agent around it.
    The attachment note stays, for the chat to draw the files from."""
    return without_late_clones_note(without_no_file_note(without_rider_note(text)))


def as_sent(text: str) -> str:
    """A transcript's user line as the person sent it: without what a runner put
    around it (`without_rider_note`, `without_attachment_note`, `without_no_file_note`,
    `without_late_clones_note`)."""
    return without_late_clones_note(without_attachment_note(without_no_file_note(without_rider_note(text))))


def _unescape(name: str) -> str:
    return re.sub(r"\\(.)", r"\1", name)


def parse(text: str) -> tuple[dict | None, str, str | None]:
    m = _MARKER.match(text)
    if m is None:
        return None, text, None
    author: dict = {"name": _unescape(m["name"])}
    if m["user"] is not None:
        author["user_id"] = int(m["user"])
    else:
        author["contact_id"] = int(m["contact"])
    return author, text[m.end():], m["turn"]


def _display_name(user) -> str:
    return (user.get_full_name() or "").strip() or user.email


# The sources a PERSON types into a chat from (`site_message`: on a host's own
# channel, relayed). Everything else that lands on a
# chat session is a program speaking: an email turn (bound to its thread's
# session by `email_thread_session`, prompt `/echo:turn --thread …`), a
# scheduled turn, an MCP/API caller, a transfer preamble.
_CHAT_ORIGINS = frozenset({"canopy_web_chat", "slack", "ace_web", "site_message"})
# `send_message` keys every send `chat:<session>:<client_id|index|nonce>`; a
# transfer (`transfer:…`) or any other enqueue on the session does not.
_SEND_KEY_PREFIX = "chat:"


def is_automatic(turn) -> bool:
    """No person wrote this turn's words: canopy started it (`initiator.system`), or an agent's
    session or canopy wrote them on a turn that runs for a person (`initiator.WRITTEN_BY`). Its
    `initiator_user` is who the work is accountable to, never who said it."""
    return (getattr(turn, "initiator_kind", "") or "") == who.SYSTEM or who.written_by(turn) is not None


def is_canopys(turn) -> bool:
    """Automatic, and canopy's own words (a child session's news, a schedule), not an agent's report."""
    return is_automatic(turn) and who.written_by(turn) in (None, who.BY_CANOPY)


#: Who a line canopy sent is from, where a list of sends names one.
CANOPY = {"name": "Canopy"}


def canopy_said(message) -> bool:
    """A stored line canopy sent: linked to its turn, with no author, typed by nobody."""
    return bool(getattr(message, "source_turn_id", None)) and not message.author and not message.typed


def automatic_name(author) -> str:
    """How a line an agent's session wrote is signed, from its stored author ("" for a person's):
    such an author names no person (`author_of`)."""
    if not isinstance(author, dict) or not author.get("name"):
        return ""
    if author.get("user_id") is not None or author.get("contact_id") is not None:
        return ""
    return f"{author['name']} (automatic)"


def is_chat_send(turn) -> bool:
    """A line sent through the chat: a person's own, or an automatic one (`is_automatic`).
    The only kind of turn whose line is matched to its transcript row, and the only
    kind the queued list shows."""
    if not turn.chat_session_id:
        return False
    if not str(getattr(turn, "idempotency_key", "") or "").startswith(_SEND_KEY_PREFIX):
        return False
    origin = getattr(turn, "origin", "") or ""
    if origin in _CHAT_ORIGINS:
        return True
    # A contact on an embedding host's widget may name `api` (contact_api allows
    # it); a contact is never an API program, so it is still a person typing.
    return origin == "api" and bool(turn.initiator_contact_id) and not turn.initiator_user_id


def author_of(turn) -> dict | None:
    """Who said a turn's line: the person, in the marker's own shape; the agent whose session wrote
    it, `{"name", "agent"}` with no person's id; or None (canopy's own, or nobody known)."""
    if is_automatic(turn):
        return None if is_canopys(turn) else who.written_by(turn)
    if turn.initiator_user_id:
        return {"name": " ".join(_display_name(turn.initiator_user).split()),
                "user_id": turn.initiator_user_id}
    if turn.initiator_contact_id:
        contact = turn.initiator_contact
        name = (getattr(contact, "display_name", "") or getattr(contact, "email", "") or "contact").strip()
        return {"name": " ".join(name.split()), "contact_id": turn.initiator_contact_id}
    return None
