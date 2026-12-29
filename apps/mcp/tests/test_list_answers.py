"""A list tool's answer fits in the caller's context, and says what it left out."""
from __future__ import annotations

import json
import re

import pytest

from apps.mcp import list_answers


def _rows(n, text="word " * 600):
    return [{"key": f"DIM-{i}", "title": f"Task {i}", "ask_body": text, "due": None, "labels": [],
             "priority": 0, "ask_open": False, "on_approve": [{"prompt": text}]} for i in range(n)]


def _len(v):
    return len(json.dumps(v, ensure_ascii=False))


def test_an_answer_that_fits_is_untouched():
    assert list_answers.shorten({"result": _rows(3)}) is None


@pytest.mark.parametrize("key", ["result", "items"])
def test_a_long_list_keeps_every_row_by_clipping_its_text(key):
    got = list_answers.shorten({key: _rows(40), "total": 40})
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert [r["key"] for r in got[key]] == [f"DIM-{i}" for i in range(40)]
    row = got[key][0]
    assert "characters]" in row["ask_body"] and "characters]" in row["on_approve"][0]["prompt"]
    assert "due" not in row and "labels" not in row
    assert row["priority"] == 0 and row["ask_open"] is False  # zero and false are answers
    assert got["total"] == 40 and "clipped" in got["shortened"]


def test_what_is_nested_in_a_row_is_counted_before_any_row_is_cut():
    rows = [{"key": f"DIM-{i}", "evidence": [{"quote": "q" * 90}] * 12} for i in range(60)]
    got = list_answers.shorten({"result": rows})
    assert [r["evidence"] for r in got["result"]] == ["[12 items]"] * 60
    assert "only counted" in got["shortened"] and "rows are here" not in got["shortened"]


def test_a_list_too_long_even_clipped_says_how_many_rows_it_kept():
    got = list_answers.shorten({"result": _rows(500)})
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert 0 < len(got["result"]) < 500
    assert f"only the first {len(got['result'])} of these 500 rows" in got["shortened"]


def test_only_list_tools_are_shortened():
    assert list_answers.is_list_tool("list_tasks", "GET")
    assert list_answers.is_list_tool("canopy_sessions_list_sessions", "GET")
    for name, method in (("get_task", "GET"), ("list_messages", "GET"), ("list_tasks", "POST"),
                         ("read_turn_messages", "GET")):
        assert not list_answers.is_list_tool(name, method)


def _session(n, text="word " * 600):
    return {"id": "s", "has_more_before": False, "oldest_loaded_turn_index": 0, "messages": [
        {"turn_index": i, "role": ("user", "tool_use", "tool_result", "assistant")[i % 4], "plaintext": text,
         "content": {}} for i in range(n)]}


def test_a_session_tail_that_fits_is_untouched():
    assert list_answers.shorten_session(_session(4)) is None


def test_a_long_session_tail_keeps_its_newest_rows_and_moves_the_cursor():
    got = list_answers.shorten_session(_session(60))
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    kept = [m["turn_index"] for m in got["messages"]]
    assert kept == list(range(kept[0], 60)) and kept[0] > 0
    assert got["oldest_loaded_turn_index"] == kept[0] and got["has_more_before"] is True
    assert f"`before` {kept[0]}" in got["shortened"]
    said = [m["plaintext"] for m in got["messages"] if m["role"] in ("user", "assistant")]
    assert said and all("characters]" not in p for p in said)  # what was said is never clipped


def test_one_huge_newest_row_is_clipped_not_dropped():
    got = list_answers.shorten_session(_session(1, "x" * 90_000))
    assert len(got["messages"]) == 1 and _len(got) <= list_answers.MAX_LIST_CHARS


def test_a_whole_session_view_too_long_for_one_answer_keeps_its_newest_rows():
    session = {**_session(0), "messages": [{"turn_index": i * 64, "role": ("user", "assistant")[i % 2],
                                            "plaintext": "word " * 600, "content": {}} for i in range(90)]}
    got = list_answers.shorten_session(session, "conversation")
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    kept = [m["turn_index"] for m in got["messages"]]
    assert kept[-1] == 89 * 64 and got["oldest_loaded_turn_index"] == kept[0] > 0
    assert got["has_more_before"] is True
    assert f"`before` {kept[0]} (it serves every row, not only this view)" in got["shortened"]


def _events(n, text="word " * 600):
    return {"events": [{"seq": i, "kind": "tool_end", "payload": {"text": text}} for i in range(1, n + 1)]}


def test_a_turn_s_events_that_fit_are_untouched():
    assert list_answers.shorten_events(_events(3)) is None


def test_long_turn_events_stop_early_and_say_where_to_read_on():
    got = list_answers.shorten_events(_events(200))
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    kept = [e["seq"] for e in got["events"]]
    assert kept == list(range(1, kept[-1] + 1)) and kept[-1] < 200
    assert f"`after` {kept[-1]}" in got["shortened"] and f"{200 - kept[-1]} later events" in got["shortened"]


def test_turn_events_that_fit_once_clipped_are_all_there():
    got = list_answers.shorten_events(_events(20))
    assert len(got["events"]) == 20 and "left out" not in got["shortened"]


def _said(n, text="word " * 600):
    return {"messages": _session(n, text)["messages"], "truncated": False, "note": ""}


def test_what_was_said_in_a_long_turn_stops_early_and_says_where_to_read_on():
    assert list_answers.shorten_turn_messages(_said(4)) is None
    got = list_answers.shorten_turn_messages(_said(300))
    assert _len(got) <= list_answers.MAX_LIST_CHARS and got["truncated"] is True
    kept = [m["turn_index"] for m in got["messages"]]
    assert kept == list(range(kept[-1] + 1)) and f"`after` {kept[-1]}" in got["shortened"]
    said = [m["plaintext"] for m in got["messages"] if m["role"] in ("user", "assistant")]
    assert said and all("characters]" not in p for p in said)


def test_one_message_longer_than_an_answer_is_clipped():
    got = list_answers.shorten_turn_messages(_said(2, "x" * 90_000))
    assert _len(got) <= list_answers.MAX_LIST_CHARS and len(got["messages"]) == 1


@pytest.mark.parametrize("content", [
    {"parts": [{"type": "text", "text": f"row {i} " + "z" * 60} for i in range(3000)]},
    {"input": {"tasks": [{"title": f"t{i}", "body": "word " * 100} for i in range(80)]}},
    {"input": {f"k{i}": "x" * 90 for i in range(400)}},
])
def test_a_tool_row_of_many_small_parts_is_short_too(content):
    rows = [{"turn_index": i, "role": "tool_result", "plaintext": "", "content": content} for i in range(3)]
    got = list_answers.shorten_turn_messages({"messages": rows, "truncated": False})
    assert _len(got) <= list_answers.MAX_LIST_CHARS and len(got["messages"]) == 3
    assert _len(list_answers.shorten_messages({"messages": rows, "has_more_before": False})) <= list_answers.MAX_LIST_CHARS


@pytest.mark.parametrize("char", ["\\", "\n", "é", "😀"])
def test_one_message_that_grows_when_written_as_json_still_fits(char):
    got = list_answers.shorten_turn_messages({"messages": [
        {"turn_index": 0, "role": "user", "plaintext": char * 200_000, "content": {"text": char * 200_000}}], "truncated": False})
    assert _len(got) <= list_answers.MAX_LIST_CHARS and "this one message" in got["shortened"]


def test_a_raw_line_is_cut_at_newlines_only():
    line = json.dumps({"text": "a\u2028b\u0085c" * 300}, ensure_ascii=False)
    for one in list_answers.shorten_raw("\n".join([line] * 100)).split("\n"):
        json.loads(one)


def test_a_raw_transcript_keeps_whole_lines_and_names_the_paged_read():
    line = json.dumps({"type": "assistant", "text": "x" * 5000})
    assert list_answers.shorten_raw(line) is None
    got = list_answers.shorten_raw("\n".join([line] * 400) + "\n").split("\n")
    assert len("\n".join(got)) <= list_answers.MAX_LIST_CHARS and got[1:] == [line] * (len(got) - 1) and len(got) > 2
    assert "read_turn_messages" in json.loads(got[0])["note"]
    assert len(list_answers.shorten_raw("y" * 2_000_000).split("\n")) == 1  # one line longer than an answer


def _info(n, text="word " * 600):
    return {"session": {"id": "s", "title": "T"}, "turn_count": n, "children": [],
            "turns": [{"id": f"t{i}", "prompt": text, "error": ""} for i in range(n)]}


def test_a_session_s_info_is_clipped_before_any_turn_is_left_out():
    assert list_answers.shorten_info(_info(3)) is None
    got = list_answers.shorten_info(_info(50))
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert [t["id"] for t in got["turns"]] == [f"t{i}" for i in range(50)]
    assert got["session"]["id"] == "s" and "not here" not in got["shortened"]


def test_a_session_s_info_too_long_even_clipped_keeps_the_newest_turns():
    info = _info(50)
    for t in info["turns"]:
        t.update({f"field_{i}": "x" * 110 for i in range(12)})
    got = list_answers.shorten_info(info)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert got["turns"][0]["id"] == "t0" and 0 < len(got["turns"]) < 50
    assert f"the {50 - len(got['turns'])} oldest turns" in got["shortened"]


def test_a_long_page_of_messages_keeps_its_newest_rows_and_names_the_next_before():
    page = {"messages": _session(60)["messages"], "has_more_before": False}
    got = list_answers.ONE_THING["list_messages"](page)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    kept = got["messages"]
    assert kept[-1]["turn_index"] == page["messages"][-1]["turn_index"] and len(kept) < 60
    assert got["has_more_before"] is True and f"`before` {kept[0]['turn_index']}" in got["shortened"]
    assert "oldest_loaded_turn_index" not in got


def test_a_page_of_messages_that_fits_is_untouched():
    assert list_answers.shorten_messages({"messages": _session(4)["messages"], "has_more_before": True}) is None


@pytest.mark.parametrize("name", ["read_turn_events", "get_session_info", "list_messages", "read_turn_messages", "list_machines",
                                  "get_machine", "get_workspace_project", "get_project", "get_autonomy", "set_autonomy", "get_task", "get_task_by_key"])
def test_the_shortened_single_reads_are_real_tools(name):
    from apps.api.api import api

    ids = {op.operation_id or op.view_func.__name__ for _, router in api._routers
           for view in router.path_operations.values() for op in view.operations}
    assert name in list_answers.ONE_THING and name in ids


def _sessions(n):
    return {"sessions": [{"id": f"s{i}", "title": f"Session {i}", "opening": "word " * 300, "project": "",
                          "members": [{"email": "a@example.com"}] * 5} for i in range(n)], "next_cursor": "abc"}


def test_a_page_that_names_its_rows_itself_fits_too():
    got = list_answers.shorten(_sessions(60), "search_sessions")
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert [r["id"] for r in got["sessions"]] == [f"s{i}" for i in range(60)]
    assert got["next_cursor"] == "abc"


def test_a_page_whose_rows_are_cut_says_its_cursor_would_skip_them():
    got = list_answers.shorten(_sessions(400), "search_sessions")
    kept = len(got["sessions"])
    assert _len(got) <= list_answers.MAX_LIST_CHARS and 0 < kept < 400
    assert f"after all 400, so for the rest ask again with `limit` {kept}" in got["shortened"]


def _points(n, low_at=None):
    return [{"at": f"2026-12-24T{i // 60:02d}:{i % 60:02d}:00Z", "mem_total_mb": 15701, "mem_used_mb": 1000 + i % 2,
             "mem_available_min_mb": 9 if i == low_at else 5000, "turns_mb": None, "cpu_pct": 1.5, "disk_free_mb": 78498,
             "disk_total_mb": 147718, "cpu_wait_pct": 0.1, "oom_kills": int(i == low_at), "turns": 1, "turn_cap": 30,
             "blocked_minutes": 1} for i in range(n)]


def test_machines_keep_their_whole_range_and_their_worst_moment_in_longer_steps():
    fleet = {"since": "s", "step_seconds": 60, "agents": [], "machines": [
        {"key": f"i-{k}", "name": f"box {k}", "points": _points(240, low_at=77)} for k in range(7)]}
    got = list_answers.ONE_THING["list_machines"](fleet)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert [m["key"] for m in got["machines"]] == [f"i-{k}" for k in range(7)]
    every = got["step_seconds"] // 60
    assert every > 1 and f"every {every} steps" in got["shortened"]
    for m in got["machines"]:
        assert len(m["points"]) == -(-240 // every) and m["points"][0]["at"] == "2026-12-24T00:00:00Z"
        assert min(p["mem_available_min_mb"] for p in m["points"]) == 9
        assert sum(p["oom_kills"] for p in m["points"]) == 1
        assert sum(p["blocked_minutes"] for p in m["points"]) == 240


def test_machines_with_much_else_to_say_still_keep_their_history():
    fleet = {"step_seconds": 600, "machines": [
        {"key": f"i-{k}", "disk_largest": [{"name": "n" * 60, "mb": 1}] * 40, "points": _points(144)} for k in range(8)]}
    got = list_answers.ONE_THING["list_machines"](fleet)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert all(isinstance(m["points"], list) and len(m["points"]) > 5 for m in got["machines"])


def test_one_machine_with_many_turns_fits_and_says_how_many_turns_are_left_out():
    one = {"step_seconds": 120, "machine": {"key": "i-1", "points": _points(180)},
           "turns": [{"id": f"t{i}", "title": "word " * 40, "error": "", "memory": [[1, 2]] * 90} for i in range(400)]}
    got = list_answers.ONE_THING["get_machine"](one)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert got["machine"]["points"] and got["turns"][0]["id"] == "t0"
    assert f"`turns` has only its first {len(got['turns'])} of 400" in got["shortened"]


def test_a_project_s_page_keeps_every_list_and_cuts_only_the_longest():
    page = {"handle": "p", "tasks": _rows(6), "draft_updates": [{"id": i, "body": "word " * 2000} for i in range(500)],
            "milestones": [{"id": 1, "title": "M"}]}
    got = list_answers.ONE_THING["get_workspace_project"](page)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert got["handle"] == "p" and len(got["tasks"]) == 6 and got["milestones"] == page["milestones"]
    assert f"`draft_updates` has only its first {len(got['draft_updates'])} of 500" in got["shortened"]


@pytest.mark.parametrize("tool", ["get_autonomy", "set_autonomy"])
def test_what_learning_may_fix_fits_and_keeps_its_level(tool):
    answer = {"level": "careful", "judged": 9, "levels": [{"level": "careful", "fixes": 3}],
              "may_fix": [{"id": i, "title": f"Finding {i}", "body": {"what_happened": "word " * 300,
                                                                      "evidence": [{"quote": "q" * 90}] * 9}}
                          for i in range(200)]}
    got = list_answers.ONE_THING[tool](answer)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert got["level"] == "careful" and got["judged"] == 9 and got["levels"] == answer["levels"]
    assert got["may_fix"][0]["id"] == 0 and got["may_fix"][0]["title"] == "Finding 0"
    assert "shortened" in got


@pytest.mark.parametrize("tool", ["list_machines", "get_machine", "get_workspace_project"])
def test_a_machine_or_project_that_fits_is_untouched(tool):
    assert list_answers.ONE_THING[tool]({"machines": [{"points": _points(3)}], "tasks": _rows(1)}) is None


def _card(notes=60_000, events=80, **fields):
    said = notes if isinstance(notes, str) else "".join(f"{i:07d}\n" for i in range(notes // 8))
    return {"key": "DIM-7", "title": "A card worked for months", "next_action": "Check again", "due": None, "notes": said,
            "events": [{"id": i, "kind": "field", "field": "next_action", "old": "o" * 400, "new": "n" * 400, "comment": ""}
                       for i in range(events)],
            "actions": [{"id": i, "action": "reply", "comment": "c" * 1900} for i in range(7, 0, -1)],
            "subtasks": [], "relations": [], **fields}


@pytest.mark.parametrize("tool", list_answers.TASK_TOOLS)
def test_a_long_card_keeps_its_fields_and_its_newest_notes_and_history(tool):
    card = _card()
    got = list_answers.ONE_THING[tool](card)
    assert _len(got) <= list_answers.MAX_LIST_CHARS
    assert (got["title"], got["next_action"]) == (card["title"], card["next_action"])
    assert got["notes"].endswith(card["notes"][-10_000:])
    assert [e["id"] for e in got["events"]] == list(range(80 - len(got["events"]), 80))
    assert [a["id"] for a in got["actions"]] == [7, 6, 5, 4, 3, 2, 1]


def test_the_older_notes_of_a_long_card_can_be_read_to_the_start_with_none_lost():
    card, read, end, asked = _card(), "", None, 0
    while end != 0:
        page = {**card, "notes": card["notes"][:end]}
        got = list_answers.shorten_task(page) or page
        found = re.match(r"\[\d+ earlier characters: `notes_to` (\d+)\] …", got["notes"])
        read, asked = got["notes"][found.end() if found else 0:] + read, asked + 1
        end = int(found[1]) if found else 0
        assert not end or f"`notes_to` {end}" in got["shortened"]
    assert read == card["notes"] and asked < 8


def test_a_card_that_fits_is_untouched():
    assert list_answers.shorten_task(_card(notes=8000, events=5)) is None


@pytest.mark.parametrize("fields", [
    {"plan": "p" * 60_000, "ask_body": "a" * 60_000}, {"on_approve": [{"prompt": "x" * 90_000}]},
    {"subtasks": [{"key": f"DIM-{i}", "title": "t" * 200, "notes": "n" * 900} for i in range(200)]},
    {"notes": "\u2028\"\\" * 20_000, "events": 0},
    {"notes": "\x01" * 60_000}, {"labels": [f"label-{i}" for i in range(3000)]},
    {"links": [{"label": f"PR {i}", "url": "https://example.com/" + "u" * 90} for i in range(1000)]},
    {"relations": [{"kind": "related", "task": {"key": f"DIM-{i}", "title": "t" * 90}} for i in range(400)]},
    {"status_names": {f"k{i}": "v" * 100 for i in range(900)}}])
def test_a_card_that_is_long_for_another_reason_fits_too(fields):
    got = list_answers.shorten_task(_card(**fields))
    assert _len(got) <= list_answers.MAX_LIST_CHARS and "too long for one answer" in got["shortened"]
    assert got["title"] == "A card worked for months" and "0 of 0" not in got["shortened"]


#: Pages that answer in full, and why.
IN_FULL = {
    "brain_read": "fits by itself, and must be read whole (`apps.brain.reading.CLIENT_RESULT_CHARS`)",
    "read_asked_session": "the words of a conversation",
    "list_human_inputs": "the words of a conversation",
    "workspace_pulse_opportunities": "two short lists, neither of which is the page",
}


@pytest.mark.guard
def test_every_page_is_shortened_or_says_why_not():
    """A route that pages under a name `shorten` does not know would answer past the client's limit."""
    from apps.mcp import api_tools

    schema = api_tools.api_schema()
    parts = schema["components"]["schemas"]

    def full(x):
        while "$ref" in x:
            x = parts[x["$ref"].rsplit("/", 1)[-1]]
        return x

    pages = {}
    for path, item in schema["paths"].items():
        op = item.get("get")
        if not op or api_tools.excluded_reason(path, "get", op):
            continue
        answers = {str(k): v for k, v in op["responses"].items()}
        shape = answers.get("200", {}).get("content", {}).get("application/json", {}).get("schema")
        asks = {p["name"] for p in op.get("parameters", [])}
        if shape and asks & {"limit", "before", "after", "cursor", "offset"}:
            fields = full(shape).get("properties", {})
            lists = {k for k, v in fields.items() if full(v).get("type") == "array"}
            if lists and "items" not in lists:
                pages[op["operationId"]] = lists
    assert len(pages) > 10
    known = {**list_answers.ONE_THING, list_answers.SESSION_TOOL: None, **IN_FULL}
    assert {n for n in pages if n not in known and n not in list_answers.PAGES} == set()
    assert {n: k for n, k in list_answers.PAGES.items() if k not in pages.get(n, ())} == {}
    assert all(list_answers.is_list_tool(n, "GET") for n in list_answers.PAGES)
