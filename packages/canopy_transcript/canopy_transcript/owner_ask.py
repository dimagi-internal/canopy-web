"""The one line a caller's session leaves for the agent's owner.

A confined session (a caller who is not the agent's owner or an admin) cannot
act on anything; its procedure ends the final message with
`For <Agent>'s owner: <the ask, one line>` (hal's `answer-caller`, ace's `ask`).
The transcript holding that line is the caller's conversation, and nobody
reviews it, so the runner lifts the line out and canopy-web puts it in the
turn's `result_note`, the part of a turn the owner reads. This module finds it; it reads nothing else and judges nothing.
"""
from __future__ import annotations

import re

from .records import read_tail_records

#: `For Hal's owner: <ask>`, alone on its line, tolerating markdown dressing
#: (`**For Hal's owner:** …`, `> For …`) and a curly apostrophe.
_LINE = re.compile(
    r"^[ \t>*_`-]*For[ \t]+([^\n'’*_`]{1,80}?)['’]s[ \t]+owner:[ \t*_`]*(\S[^\n]*?)[ \t*_`]*$",
    re.MULTILINE | re.IGNORECASE)

#: The longest line passed on. One line is the contract; this is a backstop.
MAX_CHARS = 500


#: The most owner lines passed on from one reply. The contract is one; an agent that
#: writes a second (an ask AND a note about a fault) must not lose the first.
MAX_LINES = 3


def find_all(text) -> list[str]:
    """Every owner line in `text`, normalised, de-duplicated, in reply order (at most
    `MAX_LINES`, the first ones kept). The contract is ONE line, but a reply that writes
    two (the caller's ask, then a note about something that broke) must not keep only
    the last: that dropped the ask itself and handed the owner the fault note."""
    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    for m in _LINE.finditer(text):
        name, ask = m.group(1).strip(), m.group(2).strip()
        if not (name and ask):
            continue
        line = f"For {name}'s owner: {ask}"[:MAX_CHARS]
        if line not in out:
            out.append(line)
    return out[:MAX_LINES]


def find(text) -> str | None:
    """The owner lines in `text` (`find_all`), one per line, or None."""
    lines = find_all(text)
    return "\n".join(lines) if lines else None


def final_text(records: list[dict]) -> str:
    """The text of the session's final answer: the assistant text written after
    the last user record (a prompt or a tool result) in `records`."""
    parts: list[str] = []
    for record in reversed(records):
        kind = record.get("type")
        if kind in ("system", "summary", "queue-operation") or record.get("isSidechain"):
            continue
        if kind == "user":
            break
        if kind != "assistant":
            continue
        content = (record.get("message") or {}).get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(b["text"] for b in reversed(content)
                         if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str))
    return "\n".join(reversed(parts))


def from_stop_hook(payload: dict) -> str | None:
    """The owner line(s) of the turn a `Stop` hook just ended (`find`), or None. Prefers the
    hook's own `last_assistant_message`, which newer Claude Code sends, and
    falls back to the transcript's tail."""
    line = find(payload.get("last_assistant_message"))
    if line:
        return line
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        return None
    return find(final_text(read_tail_records(path)))
