"""The transcript core: ordinals, block extraction, caps, NUL scrubbing.

These were the laptop runner's tests before the core was extracted. They live
with the code now so the cloud runner inherits the same guarantees rather than
re-proving them.
"""
import canopy_transcript as ct
from canopy_transcript import conversational_messages


def _asst(text, stop="tool_use"):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}],
                                             "stop_reason": stop}}


def _user(text):
    return {"type": "user", "message": {"content": text}}


def _ix(record, block=0):
    return ct.compose_index(record, block)


def test_conversational_messages_carry_the_composite_record_ordinal():
    """The index is derived from the RAW position in the .jsonl — records that
    produce no row (summaries) still advance it, so the ordinal is stable no
    matter how the transcript is filtered."""
    recs = [{"type": "summary"}, _user("q1"), _asst("a1"), _asst("a2")]
    assert conversational_messages(recs, -1) == [
        {"index": _ix(1), "role": "user", "text": "q1", "content": {"record": {}}},
        {"index": _ix(2), "role": "assistant", "text": "a1", "content": {}},
        {"index": _ix(3), "role": "assistant", "text": "a2", "content": {}},
    ]


def test_conversational_messages_only_after_since():
    recs = [_user("q1"), _asst("a1"), _user("q2"), _asst("a2")]
    assert [r["text"] for r in conversational_messages(recs, _ix(1))] == ["q2", "a2"]
    assert conversational_messages(recs, _ix(3)) == []


def test_tool_calls_become_rows_the_ui_can_pair():
    """A tool_use and its result carry the correlating ids the client pairs on —
    without them a stream with parallel calls is genuinely ambiguous to render."""
    recs = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash",
             "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "a.txt"}]}},
    ]
    use, result = conversational_messages(recs, -1)
    assert use == {"index": _ix(0), "role": "tool_use", "text": "",
                   "content": {"id": "toolu_1", "name": "Bash",
                               "input": {"command": "ls"}}}
    assert result == {"index": _ix(1), "role": "tool_result", "text": "a.txt",
                      "content": {"tool_use_id": "toolu_1", "is_error": False}}


def test_every_block_of_a_multi_block_record_gets_its_own_ordinal():
    """THE reason the ordinal is composite: one record can hold prose AND several
    parallel tool calls (observed live). Keying on the record alone kept only the
    first block — i.e. dropped exactly the tool calls this feature shows."""
    recs = [{"type": "assistant", "message": {"content": [
        {"type": "text", "text": "checking both"},
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "Grep", "input": {}},
    ]}}]
    rows = conversational_messages(recs, -1)
    assert [r["index"] for r in rows] == [_ix(0, 0), _ix(0, 1), _ix(0, 2)]
    assert [r["role"] for r in rows] == ["assistant", "tool_use", "tool_use"]
    # Strictly inside the record's own slots: never into the next record's.
    assert all(r["index"] < _ix(1, 0) for r in rows)


def test_ordinals_never_collide_across_records():
    """The composite ordinal is the Message primary key within a session, so a
    collision would silently drop a row (get_or_create finds the other one)."""
    recs = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": "X", "input": {}}
            for i in range(ct.BLOCK_STRIDE + 5)
        ]}},
        _asst("after"),
    ]
    rows = conversational_messages(recs, -1)
    indices = [r["index"] for r in rows]
    assert len(set(indices)) == len(indices)             # no ordinal used twice
    assert max(i for i in indices if i < _ix(1)) < _ix(1)  # never reaches record 1
    assert rows[-1]["index"] == _ix(1)
    # Overflow is REPORTED, not silently swallowed: the reserved last slot says
    # how many blocks of that record went unrecorded.
    overflow = [r for r in rows if r["content"].get("_overflow")]
    assert len(overflow) == 1
    assert overflow[0]["content"]["_overflow"] == 6  # 69 blocks - 63 kept
    assert "not recorded" in overflow[0]["text"]


def test_record_offset_shifts_the_record_not_the_composite_index():
    """An incremental batch starts partway through the file; the offset applies to
    the record ordinal, so its rows land in that record's slots exactly as a
    full-file read would have placed them."""
    recs = [{"type": "assistant", "message": {"content": [
        {"type": "text", "text": "hi"},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
    ]}}]
    assert [r["index"] for r in conversational_messages(recs, -1, record_offset=7)] == [
        _ix(7, 0), _ix(7, 1),
    ]


def test_tool_payloads_are_capped_at_the_producer():
    """A Read of a large file or a Bash dump flows to a phone over a websocket and
    into a JSONField — the cap belongs here, before the wire."""
    big = "x" * 100_000
    recs = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Write",
             "input": {"content": big}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": big}]}},
    ]
    use, result = conversational_messages(recs, -1)
    assert len(use["content"]["input"]["content"]) < ct.TOOL_INPUT_STR_MAX + 100
    assert len(result["text"]) < ct.TOOL_TEXT_MAX + 100
    assert "truncated" in result["text"]


def test_a_non_text_tool_result_still_emits_so_its_pair_resolves():
    """An image-only result that emitted nothing would leave its tool_use stuck
    rendering "running…" forever."""
    recs = [{"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": [{"type": "image"}]}]}}]
    (row,) = conversational_messages(recs, -1)
    assert row["text"] == "[image]"
    assert row["content"]["tool_use_id"] == "t1"


def test_tool_result_error_flag_survives():
    recs = [{"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
         "content": "boom"}]}}]
    (row,) = conversational_messages(recs, -1)
    assert row["content"]["is_error"] is True


def test_row_payload_is_one_shape_for_every_hop():
    """The live WS frame's `block`, the stored Message.content and the backfill
    payload are all this dict — so a row reads the same live as from history."""
    recs = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}]
    (row,) = conversational_messages(recs, -1)
    assert ct.row_payload(row) == {
        "id": "t1", "name": "Bash", "input": {"command": "ls"}, "text": "",
    }


def test_end_index_marks_the_whole_file_as_already_seen():
    """A first attach with no server marker must stream FORWARD only — every row
    of every existing record, including its last block, has to fall behind it."""
    recs = [{"type": "assistant", "message": {"content": [
        {"type": "text", "text": "a"},
        {"type": "tool_use", "id": "t1", "name": "X", "input": {}},
    ]}}]
    assert conversational_messages(recs, ct.end_index(len(recs))) == []


def test_nul_bytes_are_stripped_from_tool_payloads():
    """Postgres rejects NUL in text/jsonb, and the server writes a backfill batch
    in ONE transaction — so a single binary tool result (a Read of a compressed
    file) 500s the whole batch and the session's history can never rebuild.
    On labs, exactly one row in 683 did this."""
    recs = [
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1",
             "content": "binary\x00payload"}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Write",
             "input": {"content": "also\x00bad"}}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "prose\x00too"}]}},
    ]
    result, use, prose = conversational_messages(recs, -1)
    assert "\x00" not in result["text"]
    assert "\x00" not in use["content"]["input"]["content"]
    assert "\x00" not in prose["text"]
    # Stripped, not mangled — the surrounding content survives.
    assert result["text"] == "binarypayload"


def test_scrub_leaves_other_control_characters_alone():
    """Only NUL is rejected by Postgres; tabs/newlines/escapes are real content
    and stripping them would corrupt every terminal capture we ship."""
    assert ct.scrub("a\tb\nc\x1b[0m") == "a\tb\nc\x1b[0m"


# ── cwd -> (repo, task): the inverse the live hook path needs ───────────────

def test_parse_worktree_handles_both_observed_layouts(tmp_path):
    home = tmp_path
    (home / "emdash" / "worktrees" / "repo" / "emdash" / "task").mkdir(parents=True)
    (home / "emdash" / "worktrees" / "repo2" / "task2").mkdir(parents=True)
    assert ct.parse_emdash_worktree(
        home / "emdash/worktrees/repo/emdash/task", home=home) == ("repo", "task")
    assert ct.parse_emdash_worktree(
        home / "emdash/worktrees/repo2/task2", home=home) == ("repo2", "task2")


def test_parse_worktree_rejects_a_path_outside_the_root(tmp_path):
    """A hook fires for EVERY session on the machine, most of them not canopy's.
    A path we can't place must resolve to nothing, never to a wrong session."""
    assert ct.parse_emdash_worktree("/somewhere/else", home=tmp_path) is None


def test_task_candidates_keep_the_suffix_ambiguity_open():
    """`runner-yipnn` is either task `runner-yipnn` or task `runner` + emdash's
    de-dupe suffix. Both are offered so the caller matches against sessions it
    actually has rather than guessing."""
    assert ct.emdash_task_candidates("runner-yipnn") == ["runner-yipnn", "runner"]
    assert ct.emdash_task_candidates("plain") == ["plain"]


# --- rows_to_ship: what the server still needs ----------------------------


from canopy_transcript import rows_to_ship  # noqa: E402


def _rows(*indices):
    return [{"index": i, "role": "assistant", "text": f"r{i}"} for i in indices]


def test_ships_everything_when_the_server_holds_nothing():
    rows = _rows(0, 64, 128)
    assert rows_to_ship(rows, first_held=None, last_held=None) == rows


def test_ships_only_what_is_newer_when_the_server_has_the_head():
    rows = _rows(0, 64, 128)
    assert rows_to_ship(rows, first_held=0, last_held=64) == _rows(128)


def test_ships_the_whole_history_when_the_server_is_missing_the_head():
    """The case a max-only marker cannot express. Rows are only ever appended
    above the high-water mark, so a server holding 64..128 of a transcript that
    starts at 0 can never repair itself by streaming — labs had a session pinned
    at 8.6% for exactly this reason."""
    rows = _rows(0, 64, 128)
    assert rows_to_ship(rows, first_held=64, last_held=128) == rows


def test_an_empty_transcript_ships_nothing():
    assert rows_to_ship([], first_held=None, last_held=None) == []


def test_a_server_caught_up_to_the_end_ships_nothing():
    rows = _rows(0, 64)
    assert rows_to_ship(rows, first_held=0, last_held=64) == []


def test_index_zero_is_a_real_ordinal_not_a_falsy_marker():
    """`first_held=0` means the server holds record 0 block 0. A truthiness test
    would read it as "holds nothing" and re-ship the whole history every tick."""
    rows = _rows(0, 64)
    assert rows_to_ship(rows, first_held=0, last_held=0) == _rows(64)


def test_an_ordinary_nested_mcp_input_is_kept_whole():
    """An MCP Apps View re-reads its tool input from this copy. Labs' coaching call nests
    picture.params.topics seven levels down; at a depth cap of 6 the topics became
    ["…","…","…"] and the View failed."""
    from canopy_transcript.rows import _tool_input

    raw = {
        "run_id": 8478,
        "arguments": {
            "workers": [
                {
                    "key": "10092::cr_g02",
                    "picture": {"type": "peer_comparison", "params": {"topics": ["CL_X1", "CL_X2"]}},
                }
            ]
        },
    }
    assert _tool_input(raw) == raw


def test_pathological_nesting_is_still_cut():
    from canopy_transcript.rows import TOOL_INPUT_MAX_DEPTH, _tool_input

    deep = "leaf"
    for _ in range(TOOL_INPUT_MAX_DEPTH + 5):
        deep = {"n": deep}
    assert "…" in str(_tool_input(deep))


# --- provenance flags on user rows (record_flags) ---------------------------
# Shapes copied from live transcripts, trimmed to the fields that
# matter: a typed prompt, a skill body, a ScheduleWakeup fire, a compaction
# summary, and a subagent's own (sidechain) record.

TYPED = {"type": "user", "isSidechain": False, "promptSource": "typed",
         "turnOrigin": "human", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "okay do everything"}}
SKILL_BODY = {"type": "user", "isMeta": True, "isSidechain": False,
              "sourceToolUseID": "toolu_019YSB9iTAYw5QYH9FM1kNfd",
              "message": {"role": "user", "content": [
                  {"type": "text", "text": "# DDD — Demo-Driven Development v2\n\nOrchestrate..."}]}}
WAKEUP = {"type": "user", "isMeta": True, "isSidechain": False, "promptSource": "system",
          "turnOrigin": "scheduled", "scheduledTaskId": "ca126c93", "queuePriority": "later",
          "message": {"role": "user", "content": "Continue the DDD run …: check `watchdog check`"}}
COMPACT = {"type": "user", "isSidechain": False, "isCompactSummary": True,
           "isVisibleInTranscriptOnly": True, "turnOrigin": "scheduled",
           "message": {"role": "user", "content": "This session is being continued from a previous conversation…"}}
SIDECHAIN = {"type": "user", "isSidechain": True,
             "message": {"role": "user", "content": "Investigate the flaky test"}}


def test_user_rows_carry_their_records_provenance():
    rows = {name: ct.rows_for_record(rec)[0]["content"]["record"]
            for name, rec in [("typed", TYPED), ("skill", SKILL_BODY), ("wakeup", WAKEUP),
                              ("compact", COMPACT), ("side", SIDECHAIN)]}
    assert rows["typed"] == {"prompt_source": "typed", "turn_origin": "human"}
    assert rows["skill"] == {"meta": True, "source_tool_use_id": "toolu_019YSB9iTAYw5QYH9FM1kNfd"}
    assert rows["wakeup"] == {"meta": True, "prompt_source": "system", "turn_origin": "scheduled"}
    assert rows["compact"] == {"compact_summary": True, "turn_origin": "scheduled"}
    assert rows["side"] == {"sidechain": True}


def test_a_user_row_says_when_it_was_written():
    """It can reach the server days later, and the server judges "wrote lately" by it."""
    at = "2026-12-20T10:00:00.000Z"
    assert ct.rows_for_record({**TYPED, "timestamp": at})[0]["content"]["record"]["at"] == at


def test_flags_ride_the_stored_payload_but_never_assistant_or_tool_rows():
    """`row_payload` is what Message.content stores, so the flags reach the DB
    through the existing wire with no server change to ingest."""
    [row] = conversational_messages([TYPED], -1)
    assert ct.row_payload(row) == {"record": {"prompt_source": "typed", "turn_origin": "human"},
                                   "text": "okay do everything"}
    result = {"type": "user", "isMeta": False, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}
    assert "record" not in ct.rows_for_record(result)[0]["content"]
    assert ct.rows_for_record(_asst("hi"))[0]["content"] == {}


def test_an_older_claude_code_prompt_still_says_it_was_captured():
    """No flags at all is `{}` — present, so a reader can tell "captured, and a
    person typed it" from a row shipped before provenance existed."""
    assert ct.rows_for_record(_user("hello"))[0]["content"] == {"record": {}}


def test_record_usage_reads_one_model_call():
    from canopy_transcript import record_usage

    usage = {"input_tokens": 3, "output_tokens": 40, "cache_read_input_tokens": 900,
             "cache_creation_input_tokens": 12}
    rec = {"type": "assistant", "timestamp": "2026-10-01T10:00:00Z",
           "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage, "content": "hi"}}
    assert record_usage(rec) == {
        "message_id": "msg_1", "model": "claude-opus-5-5", "input_tokens": 3, "output_tokens": 40,
        "cache_read_tokens": 900, "cache_creation_tokens": 12, "cache_1h_tokens": 0, "web_searches": 0, "fast": False,
        "at": "2026-10-01T10:00:00Z"}
    synthetic = {"type": "assistant", "message": {"model": "<synthetic>", "usage": usage, "content": "x"}}
    assert record_usage(synthetic) == {} and record_usage({"type": "user", "message": {}}) == {}


def test_an_assistant_call_says_how_full_the_window_was_on_its_last_row():
    """input + both cache counts is the prompt the call sent — the window's fill.
    One per call, on the record's last row (a tool call here), so a reader takes
    the newest row carrying it."""
    usage = {"input_tokens": 5, "output_tokens": 70, "cache_read_input_tokens": 120_000,
             "cache_creation_input_tokens": 4_000}
    rec = {"type": "assistant", "message": {
        "model": "claude-opus-5-5", "usage": usage, "stop_reason": "tool_use",
        "content": [{"type": "text", "text": "looking"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}}
    rows = ct.rows_for_record(rec)
    assert "usage" not in rows[0]["content"]
    assert rows[-1]["content"]["usage"] == {"context_tokens": 124_005, "model": "claude-opus-5-5"}
    # It rides the wire payload, so live frames and stored rows both carry it.
    assert ct.row_payload({**rows[-1], "index": 0})["usage"]["context_tokens"] == 124_005


def test_a_subagent_or_synthetic_call_says_nothing_about_the_window():
    usage = {"input_tokens": 5, "cache_read_input_tokens": 9_000}
    side = {"type": "assistant", "isSidechain": True,
            "message": {"model": "m", "usage": usage, "content": "x"}}
    synthetic = {"type": "assistant", "message": {"model": "<synthetic>", "usage": usage, "content": "x"}}
    assert ct.record_window(side) == {} and ct.record_window(synthetic) == {}
    assert "usage" not in ct.rows_for_record(side)[0]["content"]
    assert ct.record_window({"type": "assistant", "message": {"content": "x"}}) == {}


# --- resource links survive the cut -------------------------------------------------

import json as _json

from canopy_transcript.rows import TOOL_TEXT_MAX, rows_for_record, tool_result_links

_LINK = {"type": "resource_link", "uri": "labs-result://abc", "name": "Visits", "mimeType": "application/json",
         "description": "ignored", "_meta": {"rows": [1]}}
_KEPT = {"type": "resource_link", "uri": "labs-result://abc", "name": "Visits", "mimeType": "application/json"}
_FACTS = _json.dumps({"row_count": 40, "sample": ["x" * 200] * 60})


def _result_row(content):
    rec = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": content}]}}
    [row] = rows_for_record(rec)
    return row


def test_a_direct_link_after_long_facts_is_kept_whole():
    row = _result_row([{"type": "text", "text": _FACTS}, _LINK])
    assert len(_FACTS) > TOOL_TEXT_MAX and "truncated" in row["text"]
    assert row["content"] == {"tool_use_id": "t1", "is_error": False, "resource_links": [_KEPT]}


def test_a_link_inside_a_gateway_answer_is_kept_whole():
    answer = {"site": "s", "tool": "q", "is_error": False, "content": [{"type": "text", "text": _FACTS}],
              "links": [_LINK], "structured": _json.loads(_FACTS)}
    row = _result_row([{"type": "text", "text": _json.dumps(answer)}])
    assert row["content"]["resource_links"] == [_KEPT]
    # ...and the older shape, a link inside `content`, after the facts.
    old = {**answer, "links": [], "content": [{"type": "text", "text": _FACTS}, _LINK]}
    assert _result_row(_json.dumps(old))["content"]["resource_links"] == [_KEPT]


def test_links_are_bounded_and_a_plain_result_has_none():
    many = [{**_LINK, "uri": f"labs-result://{i}"} for i in range(30)]
    assert len(tool_result_links(many)) == 10
    assert tool_result_links([{**_LINK, "uri": "x:" + "y" * 3000}]) == []
    # The SDK's URI bound: 256 characters, no more.
    assert tool_result_links([{**_LINK, "uri": "labs-result://" + "y" * 242}])
    assert tool_result_links([{**_LINK, "uri": "labs-result://" + "y" * 243}]) == []
    assert "resource_links" not in _result_row("just text")["content"]


# --- a message taken mid-turn (queued_command) ------------------------------
# Shapes from a live transcript, trimmed: a person's follow-up
# Claude Code handed to the model mid-turn, and a background-task notice that
# came through the same queue.

QUEUED_PROMPT = {"type": "attachment", "isSidechain": False, "attachment": {
    "type": "queued_command", "prompt": "No this should be owner not admin",
    "commandMode": "prompt", "origin": {"kind": "human"}, "humanTurn": True}}
QUEUED_TASK_NOTICE = {"type": "attachment", "isSidechain": False, "attachment": {
    "type": "queued_command", "prompt": "<task-notification>\n<task-id>b1</task-id>",
    "commandMode": "task-notification",
    "origin": {"kind": "task-notification", "producer": "session-task"}}}


def test_a_message_taken_mid_turn_is_a_user_row():
    """Mid-turn, Claude Code records a person's message only as a
    `queued_command` attachment. Dropped, the send never landed: the chat held
    it at "sending to agent…" while the agent worked on it, then lost it."""
    records = [_asst("running the suite"), QUEUED_PROMPT, _asst("owner it is")]
    rows = conversational_messages(records, -1)
    assert [(r["index"], r["role"], r["text"]) for r in rows] == [
        (_ix(0), "assistant", "running the suite"),
        (_ix(1), "user", "No this should be owner not admin"),
        (_ix(2), "assistant", "owner it is"),
    ]
    assert rows[1]["content"]["record"] == {"turn_origin": "human", "queued": True}


def test_claude_codes_own_queued_notices_and_other_attachments_are_not_rows():
    assert ct.rows_for_record(QUEUED_TASK_NOTICE) == []
    assert ct.rows_for_record({"type": "attachment",
                               "attachment": {"type": "total_tokens_reminder"}}) == []


def test_the_line_claude_code_writes_on_resume_is_not_the_agents_answer():
    def rec(model, content):
        return {"type": "assistant", "message": {"model": model, "role": "assistant", "content": content}}

    said = [{"type": "text", "text": "No response requested."}]
    assert rows_for_record(rec("<synthetic>", said)) == []
    assert rows_for_record(rec("<synthetic>", "No response requested.")) == []
    # A model's own words, and Claude Code's other notices (a usage cap), stay.
    assert [r["text"] for r in rows_for_record(rec("claude-opus-5-5", said))] == ["No response requested."]
    assert rows_for_record(rec("<synthetic>", [{"type": "text", "text": "You've hit your weekly limit"}]))
