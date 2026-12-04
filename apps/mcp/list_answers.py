"""A list tool's answer, kept small enough to arrive in the caller's context.

Claude Code saves a longer tool result to a file and hands the agent an error naming it, so a
list of tasks was read with `jq` instead of read. A long list answer is shortened here, least
harmful first: empty fields go, then long text is clipped (each clip says how much it left
out), then lists and objects inside a row become a count, and only then are rows cut from the end. `shortened` beside the rows says what was done
and how to read the rest. An answer that fits is untouched.

Lists only. A tool that reads one thing, or the words of a conversation, answers in full.
"""
from __future__ import annotations

import json
import re

#: Characters of the serialized answer a list may take. Below the 50,000 a client accepts
#: (`apps.brain.reading.CLIENT_RESULT_CHARS`), which also has to hold the envelope and the note.
MAX_LIST_CHARS = 45_000
#: How long a string may be, and whether what is nested in a row becomes a count: tried in turn until the answer fits.
STEPS = ((1000, False), (300, False), (300, True), (120, True))
#: Lists whose rows ARE the content someone came to read.
WHOLE = frozenset({"list_messages", "list_steps"})

_LIST_NAME = re.compile(r"(?:^|_)list_")
_EMPTY = (None, "", [], {})


def is_list_tool(name: str, method: str) -> bool:
    return method.upper() == "GET" and bool(_LIST_NAME.search(name)) and name not in WHOLE


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _without_empty(row):
    return {k: v for k, v in row.items() if v not in _EMPTY} if isinstance(row, dict) else row


def _clip(value, keep: int):
    if isinstance(value, str):
        return value if len(value) <= keep + 40 else f"{value[:keep]}… [+{len(value) - keep} characters]"
    if isinstance(value, list):
        return [_clip(v, keep) for v in value]
    if isinstance(value, dict):
        return {k: _clip(v, keep) for k, v in value.items()}
    return value


def _counted(row):
    """The row with each list or object inside it replaced by how much it held."""
    if not isinstance(row, dict):
        return row
    return {k: f"[{len(v)} {'items' if isinstance(v, list) else 'fields'}]" if isinstance(v, (list, dict)) else v
            for k, v in row.items()}


def shorten(answer: dict) -> dict | None:
    """`answer` made to fit, or None when it already does (or holds no one list to shorten).

    `answer` is a tool's structured content: `{"result": [...]}` for a route that answers a
    list, or a page object with its rows in `items`."""
    key = next((k for k in ("result", "items") if isinstance(answer.get(k), list)), None)
    if key is None or _size(answer) <= MAX_LIST_CHARS:
        return None
    total = len(answer[key])
    rows = [_without_empty(r) for r in answer[key]]
    did = ["empty fields are left out"]
    room = MAX_LIST_CHARS - _size({**answer, key: []}) - 500  # the note
    if _size(rows) > room:
        whole = rows
        for keep, count in STEPS:
            rows = [_clip(_counted(r) if count else r, keep) for r in whole]
            if _size(rows) <= room:
                break
        did.append(f"text over {keep} characters is clipped")
        if count:
            did.append("lists and objects inside a row are only counted")
    if _size(rows) > room:
        kept, used = [], 2
        for row in rows:
            used += _size(row) + 2
            if used > room:
                break
            kept.append(row)
        rows = kept
        did.append(f"only the first {len(rows)} of these {total} rows are here")
    note = (f"This list was too long for one answer: {'; '.join(did)}. Ask for less (a filter, or `limit` where "
            "the tool has one), or read one row with its own tool, to get everything. Never write clipped text back.")
    return {**answer, key: rows, "shortened": note}
