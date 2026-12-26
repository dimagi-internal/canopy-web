"""A list tool's answer, kept small enough to arrive in the caller's context.

Claude Code saves a longer tool result to a file and hands the agent an error naming it, so a
list of tasks was read with `jq` instead of read. A long list answer is shortened here, least
harmful first: empty fields go, then long text is clipped (each clip says how much it left
out), then lists and objects inside a row become a count, and only then are rows cut from the end. `shortened` beside the rows says what was done
and how to read the rest. An answer that fits is untouched.

A session's transcript (`SESSION_TOOL`, its default tail and every whole-session `view`) is shortened too
(`shorten_session`): it starts later, says so and names the cursor for the rest. So are a
page of its messages (`shorten_messages`), a turn's events (`shorten_events`, which stops earlier)
and a session's info (`shorten_info`).
Any other tool that reads one thing, or the words of a conversation, answers in full.
"""
from __future__ import annotations

import json
import re

#: Characters of the serialized answer a list may take. Below the 50,000 a client accepts
#: (`apps.brain.reading.CLIENT_RESULT_CHARS`), which also has to hold the envelope and the note.
MAX_LIST_CHARS = 45_000
#: How long a string may be, and whether what is nested in a row becomes a count: tried in turn until the answer fits.
STEPS = ((1000, False), (300, False), (300, True), (120, True))
#: Pages that carry their rows under a name of their own: tool -> that name. `apps/mcp/tests/test_list_answers.py`
#: holds this to the routes, so a new page is either here or named there with why it answers in full.
PAGES = {"search_sessions": "sessions", "brain_state_runs": "runs", "brain_state_links": "links",
         "list_meetings": "meetings", "list_capability_leases": "leases", "list_timeline": "events",
         "list_my_memory_searches": "searches", "get_memory_page_searches": "searches",
         "get_memory_page_audit": "events", "knowledge_search": "entities"}
#: Lists whose rows ARE the content someone came to read.
WHOLE = frozenset({"list_messages", "list_steps"})

#: The session read: its transcript's tail, or the whole session in a named `view`.
SESSION_TOOL = "canopy_sessions_get_session"
#: How long a tool call's or result's string may be in a tail that does not fit.
TOOL_ROW_CHARS = 1000
#: A page of a session's messages, read backward from `before`.
MESSAGES_TOOL = "list_messages"
#: A turn's ledger, read forward from `after`; and everything stored about a session.
EVENTS_TOOL, INFO_TOOL = "read_turn_events", "get_session_info"
_TOOL_ROLES = ("tool_use", "tool_result")

_LIST_NAME = re.compile(r"(?:^|_)list_")
#: What a page calls the position its next one starts from.
_CURSORS = ("next_cursor", "next_before")
_EMPTY = (None, "", [], {})


def is_list_tool(name: str, method: str) -> bool:
    return method.upper() == "GET" and (name in PAGES or bool(_LIST_NAME.search(name))) and name not in WHOLE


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


def shorten(answer: dict, tool: str = "") -> dict | None:
    """`answer` made to fit, or None when it already does (or holds no one list to shorten).

    `answer` is a tool's structured content: `{"result": [...]}` for a route that answers a
    list, or a page object with its rows in `items` (`PAGES` names the `tool`s that call them something else)."""
    key = next((k for k in ("result", "items", PAGES.get(tool)) if isinstance(answer.get(k), list)), None)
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
        if any(answer.get(c) for c in _CURSORS):
            did.append(f"its cursor goes on after all {total}, so for the rest ask again with `limit` {max(1, len(rows))}")
    note = (f"This list was too long for one answer: {'; '.join(did)}. Ask for less (a filter, or `limit` where "
            "the tool has one), or read one row with its own tool, to get everything. Never write clipped text back.")
    return {**answer, key: rows, "shortened": note}


def shorten_session(answer: dict, view: str = "") -> dict | None:
    """A session's transcript made to fit, or None when it already does: its default tail, or `view`.

    Tool calls and results are clipped first, then the oldest rows go: the cursor moves with
    them, so `list_messages` reads on from where this starts. The newest row always stays."""
    rows = answer.get("messages")
    if not isinstance(rows, list) or not rows or _size(answer) <= MAX_LIST_CHARS:
        return None
    kept, cut = _newest_that_fit(answer)
    oldest = kept[0]["turn_index"]
    hint = (" (it serves every row, not only this view)" if view not in ("", "full")
            else ". Only what people typed: `view` \"userinput\"")
    note = (f"This session was too long for one answer: tool calls and results over {TOOL_ROW_CHARS} characters "
            f"are clipped{f', and the {cut} oldest rows are left out' if cut else ''}. Earlier rows: `list_messages` "
            f"with `before` {oldest}{hint}.")
    return {**answer, "messages": kept, "oldest_loaded_turn_index": oldest,
            "has_more_before": bool(cut) or bool(answer.get("has_more_before")), "shortened": note}


def shorten_messages(answer: dict) -> dict | None:
    """A page of a session's messages made to fit, or None when it already does: as its tail, tool
    calls and results are clipped, then the oldest rows wait for the next page."""
    rows = answer.get("messages")
    if not isinstance(rows, list) or not rows or _size(answer) <= MAX_LIST_CHARS:
        return None
    kept, cut = _newest_that_fit(answer)
    note = (f"This page was too long for one answer: tool calls and results over {TOOL_ROW_CHARS} characters are clipped"
            f"{f', and its {cut} oldest rows are left out' if cut else ''}. Earlier rows: `before` "
            f"{kept[0]['turn_index']}.")
    return {**answer, "messages": kept, "has_more_before": bool(cut) or bool(answer.get("has_more_before")),
            "shortened": note}


def _newest_that_fit(answer: dict) -> tuple[list, int]:
    """The newest `messages` that fit, tool rows clipped, and how many older ones do not. The newest always stays."""
    rows = answer["messages"]
    room = MAX_LIST_CHARS - _size({**answer, "messages": []}) - 500  # the note
    clipped = [_clip(r, TOOL_ROW_CHARS) if r.get("role") in _TOOL_ROLES else r for r in rows]
    kept, used = [], 2
    for row in reversed(clipped):
        used += _size(row) + 2
        if used > room:
            break
        kept.append(row)
    kept = kept[::-1] or [_clip(clipped[-1], TOOL_ROW_CHARS)]
    return kept, len(rows) - len(kept)


def _leading(rows: list, room: int) -> list:
    """The rows from the start that fit in `room`; always at least the first."""
    kept, used = [], 2
    for row in rows:
        used += _size(row) + 2
        if used > room and kept:
            break
        kept.append(row)
    return kept


def shorten_events(answer: dict) -> dict | None:
    """A turn's events made to fit, or None when they already do: long payload text is clipped,
    then the page stops early and says which `after` reads on, so none is lost."""
    rows = answer.get("events")
    if not isinstance(rows, list) or not rows or _size(answer) <= MAX_LIST_CHARS:
        return None
    room = MAX_LIST_CHARS - _size({**answer, "events": []}) - 500  # the note
    kept = _leading([_clip(r, TOOL_ROW_CHARS) for r in rows], room)
    cut = len(rows) - len(kept)
    note = (f"These events were too long for one answer: text over {TOOL_ROW_CHARS} characters is clipped"
            f"{f', and {cut} later events are left out: read on with `after` ' + str(kept[-1]['seq']) if cut else ''}. "
            "What was said in the turn: `read_turn_messages`.")
    return {**answer, "events": kept, "shortened": note}


def shorten_info(answer: dict) -> dict | None:
    """A session's info made to fit, or None when it already does: empty fields of its turns go,
    long text is clipped, then the oldest turns are left out (they come newest first)."""
    turns = answer.get("turns")
    if not isinstance(turns, list) or _size(answer) <= MAX_LIST_CHARS:
        return None
    whole = {**answer, "turns": [_without_empty(t) for t in turns]}
    for keep in (1000, 300, 120):
        short = _clip(whole, keep)
        if _size(short) <= MAX_LIST_CHARS - 500:  # the note
            break
    else:
        room = MAX_LIST_CHARS - 500 - _size({**short, "turns": []})
        short["turns"] = _leading(short["turns"], room)
    cut = len(turns) - len(short["turns"])
    note = (f"This was too long for one answer: text over {keep} characters is clipped and a turn's empty fields are "
            f"left out{f', and the {cut} oldest turns are not here' if cut else ''}. One turn in full: `get_turn`.")
    return {**short, "shortened": note}


#: What reads one thing and is still shortened, by tool.
ONE_THING = {EVENTS_TOOL: shorten_events, INFO_TOOL: shorten_info, MESSAGES_TOOL: shorten_messages}
