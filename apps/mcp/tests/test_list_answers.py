"""A list tool's answer fits in the caller's context, and says what it left out."""
from __future__ import annotations

import json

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
