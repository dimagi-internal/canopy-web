"""A list tool's answer, kept small enough to arrive in the caller's context.

Claude Code saves a longer tool result to a file and hands the agent an error naming it, so a
list of tasks was read with `jq` instead of read. A long list answer is shortened here, least
harmful first: empty fields go, then long text is clipped (each clip says how much it left
out), then lists and objects inside a row become a count, and only then are rows cut from the end. `shortened` beside the rows says what was done
and how to read the rest. An answer that fits is untouched.

A session's transcript (`SESSION_TOOL`, its default tail and every whole-session `view`) is shortened too
(`shorten_session`): it starts later, says so and names the cursor for the rest. So are a
page of its messages (`shorten_messages`), a turn's events and messages (`shorten_events`, `shorten_turn_messages`, which stop earlier), its raw transcript (`shorten_raw`)
and a session's info (`shorten_info`).
Machines (`shorten_machines`) keep their whole time range, in longer steps. An app is told without its pages' code (`shorten_app`). A project's page
(`shorten_parts`) holds several lists, each shortened as a list is. A card (`shorten_task`) keeps its fields and the
newest of its notes and history, and says how to read the older ones.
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
         "get_memory_page_audit": "events", "knowledge_search": "entities", "my_audits": "pending",
         "workspace_usage_records": "records"}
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
#: What was said in a turn, read forward from `after`; and the raw lines it is made from.
TURN_MESSAGES_TOOL, RAW_TOOL = "read_turn_messages", "read_turn_transcript"
#: The cloud machines with their history, one of them, and a project's page.
MACHINES_TOOL, MACHINE_TOOL, PROJECT_TOOL = "list_machines", "get_machine", "get_workspace_project"
#: What learning may fix with nobody asked: a few numbers beside up to 200 whole findings.
AUTONOMY_TOOLS = ("get_autonomy", "set_autonomy")
#: The least the machines' histories may take of an answer, however long the rest is.
MIN_POINTS_CHARS = 13_000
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


def _tool_row(row: dict) -> dict:
    """A tool call's or result's row, short: its long text clipped, and of a long list or object inside it only the start, so a
    result of a thousand small parts is as short as one long string."""
    row = _clip(row, TOOL_ROW_CHARS)
    for most in (20, 5, 1):
        if _size(row) <= 6 * TOOL_ROW_CHARS:
            return row
        row = _starts(row, most)
    return row if _size(row) <= 6 * TOOL_ROW_CHARS else _clip(row, 100)


def _starts(value, most: int):
    if isinstance(value, list):
        return [_starts(v, most) for v in value[:most]] + ([f"… [+{len(value) - most} items]"] if len(value) > most else [])
    if isinstance(value, dict):
        fields = list(value.items())[:max(20, most)]  # a row's own fields are fewer
        more = {"…": f"[+{len(value) - len(fields)} fields]"} if len(value) > len(fields) else {}
        return {**{k: _starts(v, most) for k, v in fields}, **more}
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
    clipped = [_tool_row(r) if r.get("role") in _TOOL_ROLES else r for r in rows]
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
    kept = _leading([_tool_row(r) for r in rows], room)
    cut = len(rows) - len(kept)
    note = (f"These events were too long for one answer: text over {TOOL_ROW_CHARS} characters is clipped"
            f"{f', and {cut} later events are left out: read on with `after` ' + str(kept[-1]['seq']) if cut else ''}. "
            "What was said in the turn: `read_turn_messages`.")
    return {**answer, "events": kept, "shortened": note}


def shorten_turn_messages(answer: dict) -> dict | None:
    """What was said in a turn made to fit, or None when it already does: tool calls and results are clipped, then
    the page stops early and says which `after` reads on."""
    rows = answer.get("messages")
    if not isinstance(rows, list) or not rows or _size(answer) <= MAX_LIST_CHARS:
        return None
    room = MAX_LIST_CHARS - _size({**answer, "messages": []}) - 500  # the note
    kept = _leading([_tool_row(r) if r.get("role") in _TOOL_ROLES else r for r in rows], room)
    whole, part = kept[0], room // 2
    while _size(kept) > room:                  # one message longer than an answer: its start
        kept, part = [_clip(whole, part)], part // 2
    cut = len(rows) - len(kept)
    note = (f"These messages were too long for one answer: tool calls and results over {TOOL_ROW_CHARS} characters are clipped"
            f"{', and so is this one message' if kept[0] is not whole else ''}"
            f"{f', and {cut} later messages are left out: read on with `after` ' + str(kept[-1]['turn_index']) if cut else ''}.")
    return {**answer, "messages": kept, "truncated": bool(cut) or bool(answer.get("truncated")), "shortened": note}


def shorten_raw(text: str) -> str | None:
    """A turn's raw transcript made to fit, or None when it already does: its first whole lines, after one that says so."""
    if len(text) <= MAX_LIST_CHARS:
        return None
    lines = text.rstrip("\n").split("\n")
    kept, used = [], 0
    for line in lines:
        used += len(line) + 1
        if used > MAX_LIST_CHARS - 500:  # the note
            break
        kept.append(line)
    note = {"type": "shortened", "note": (
        f"This transcript is {len(text):,} characters in {len(lines)} lines, too long for one answer: here are its first "
        f"{len(kept)} lines. What was said and done in the turn, in pages: `{TURN_MESSAGES_TOOL}`.")}
    return "\n".join([json.dumps(note), *kept])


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


def shorten_parts(answer: dict, did: tuple = ()) -> dict | None:
    """An object that holds several lists made to fit, or None when it already does: each list's rows are
    shortened as `shorten` does, then the longest list loses its last rows, as often as it takes.
    `did` is what the caller already left out, for the note."""
    if _size(answer) <= MAX_LIST_CHARS:
        return {**answer, "shortened": _parts_note(did)} if did else None
    room = MAX_LIST_CHARS - 1000  # the note
    lists = {k: [_without_empty(r) for r in v] for k, v in answer.items() if isinstance(v, list)}
    for keep, count in STEPS:
        short = {k: [_clip(_counted(r) if count else r, keep) for r in lists[k]] if k in lists else _clip(v, keep)
                 for k, v in answer.items()}
        if _size(short) <= room:
            break
    said = [*did, "empty fields of a row are left out", f"text over {keep} characters is clipped"]
    if count:
        said.append("lists and objects inside a row are only counted")
    while _size(short) > room:
        longest = max(lists, key=lambda k: _size(short[k]), default=None)
        if longest is None or len(short[longest]) < 2:
            break
        size = _size(short[longest])
        fewer = _leading(short[longest], max(size - (_size(short) - room), size // 2))
        short[longest] = fewer if len(fewer) < len(short[longest]) else fewer[:-1]
    said += [f"`{k}` has only its first {len(short[k])} of {len(v)}" for k, v in lists.items() if len(short[k]) < len(v)]
    return {**short, "shortened": _parts_note(said)}


def shorten_app(answer: dict, code: str | None = None) -> dict | None:
    """An installed app made to fit, or None when it already does or one page's `code` was asked for: what its pages are
    made of goes first, since a page's own code can be asked for."""
    if code is not None or _size(answer) <= MAX_LIST_CHARS:
        return None
    pages = [{**p, "code": "", "fills": {}, "code_left_out": True} if p.get("kind") != "bundle" else p for p in answer.get("pages") or []]
    return shorten_parts({**answer, "pages": pages, "manifest": None}, (
        "the code of its pages and its manifest are left out (one page's code: `code` with the page's slug)",))


def _parts_note(did) -> str:
    return (f"This was too long for one answer: {'; '.join(did)}. A list's own tool, or a shorter time range where "
            "there is one, has the rest. Never write clipped text back.")


#: How steps of a machine's history become one: the worst moment stays the worst. What is not named is the last step's.
_JOIN = {**dict.fromkeys(("mem_used_mb", "turns_mb"), lambda v: round(sum(v) / len(v))),
         "cpu_pct": lambda v: round(sum(v) / len(v), 1),
         **dict.fromkeys(("mem_available_min_mb", "disk_free_mb"), min),
         **dict.fromkeys(("swap_used_mb", "cpu_wait_pct", "memory_wait_pct", "io_wait_pct", "turns"), max),
         **dict.fromkeys(("oom_kills", "blocked_minutes"), sum)}


def _joined(points: list[dict]) -> dict:
    """Some consecutive steps of a machine's history as one, at the time of the first."""
    out = {"at": points[0]["at"]}
    for key in {k: None for p in points for k in p if k != "at"}:
        values = [p[key] for p in points if p.get(key) is not None]
        if values:
            out[key] = _JOIN.get(key, lambda v: v[-1])(values)
    return out


def shorten_machines(answer: dict) -> dict | None:
    """The machines, or one, made to fit, or None when they already do: their histories keep the whole range in
    longer steps, then what is still too long is shortened as `shorten_parts` does."""
    if _size(answer) <= MAX_LIST_CHARS:
        return None
    machines = answer["machines"] if "machines" in answer else [answer.get("machine") or {}]
    histories, every = [m.get("points") or [] for m in machines], 1
    room = max(MIN_POINTS_CHARS, MAX_LIST_CHARS - 1500 - (_size(answer) - _size(histories)))
    joined = histories
    while _size(joined) > room and max(map(len, joined)) > 1:
        every += 1
        joined = [[_joined(h[i:i + every]) for i in range(0, len(h), every)] for h in histories]
    if every == 1:
        return shorten_parts(answer)
    short = [{**m, "points": p} for m, p in zip(machines, joined)]
    return shorten_parts({**answer, **({"machines": short} if "machines" in answer else {"machine": short[0]}),
                          "step_seconds": every * (answer.get("step_seconds") or 0)},
                         (f"every {every} steps of a machine's history are joined into one, which keeps their worst moment",))


#: One card of a board, by its key and by its agent. The first also carries the card's history.
TASK_TOOLS = ("get_task_by_key", "get_task")
#: The most of a card's notes one answer holds: their end, where the newest are.
NOTES_CHARS = 16_000
#: What of a card is written oldest first, so that its end is what matters.
NEWEST_LAST = ("notes", "events")


def shorten_task(answer: dict) -> dict | None:
    """A card made to fit, or None when it already does: its own fields stay, of its notes only the end (the newest are
    written last), of its history the newest rows, and of whatever else is long the start."""
    if _size(answer) <= MAX_LIST_CHARS:
        return None
    short, cut = dict(answer), set()
    for key in ("events", "actions", "subtasks", "relations"):
        if isinstance(short.get(key), list):
            short[key] = [_clip(_without_empty(r), 300) for r in short[key]]
    if len(short.get("notes") or "") > NOTES_CHARS:
        short["notes"] = short["notes"][-NOTES_CHARS:]
        cut.add("notes")
    while _size(short) > MAX_LIST_CHARS - 2000:  # the note
        # The longest gives way first, by a tenth, so that what is kept fills the answer.
        key = max(short, key=lambda k: _size(short[k]))
        value, newest_last = short[key], key in NEWEST_LAST
        cut.add(key)
        if isinstance(value, (str, list)) and len(value) > 1:
            keep = max(1, len(value) * 9 // 10)
            short[key] = value[-keep:] if newest_last else value[:keep]
        elif (clipped := _clip(value, 300)) != value:
            short[key] = clipped
        else:
            short[key] = None if isinstance(value, str) else f"[{len(value)} not shown]"
    did = ["in its history and subtasks, empty fields are left out and text over 300 characters is clipped"]
    for key in sorted(cut):
        whole, kept, end = answer[key], short[key], "last" if key in NEWEST_LAST else "first"
        if key == "notes":
            start = len(whole) - len(kept or "")
            short[key] = f"[{start} earlier characters: `notes_to` {start}] …{kept}"
            did.append(f"`notes` holds characters {start} to {len(whole)}; for the ones before, ask again with `notes_to` {start}")
        elif isinstance(kept, (str, list)) and type(kept) is type(whole):
            did.append(f"`{key}` has only its {end} {len(kept)} of {len(whole)}{' characters' if isinstance(whole, str) else ''}")
        else:
            did.append(f"`{key}` is not shown")
    note = f"This card was too long for one answer: {'; '.join(did)}. Never write clipped text back."
    return {**short, "shortened": note}


#: An installed app: its pages' code is most of it.
APP_TOOL = "get_workspace_app"
#: What is not one list and is still shortened, by tool.
ONE_THING = {EVENTS_TOOL: shorten_events, TURN_MESSAGES_TOOL: shorten_turn_messages, INFO_TOOL: shorten_info, MESSAGES_TOOL: shorten_messages,
             MACHINES_TOOL: shorten_machines, MACHINE_TOOL: shorten_machines, PROJECT_TOOL: shorten_parts, "get_project": shorten_parts,
             **dict.fromkeys(AUTONOMY_TOOLS, shorten_parts), **dict.fromkeys(TASK_TOOLS, shorten_task)}
