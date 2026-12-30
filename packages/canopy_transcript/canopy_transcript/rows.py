"""Transcript records -> chat rows, with composite ordinals and payload caps.

The one place that knows how a Claude Code content block becomes a row canopy
can store and render. Both runners call this; before it existed they had
separate implementations that had already drifted apart in fidelity.
"""
from __future__ import annotations

import json

from .narration import spoken_text


def user_text(content) -> str:
    """A user record's text - a bare string, or the text blocks of a content list."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
    return ""


def assistant_text(content) -> str:
    """An assistant record's spoken output - text blocks and narration (`narration.py`),
    never reasoning.

    Used by the live chat bridge, which ships prose alone; `rows_for_record` is
    the full-fidelity reader that also emits tool rows.
    """
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "".join(spoken_text(b) for b in content).strip()


# --- Transcript ordinals -----------------------------------------------------
#
# One transcript RECORD can carry several content blocks, and since tool calls
# became renderable each block is its own chat row — so the raw line ordinal is
# no longer a unique key. `turn_index` is a single integer (unique per session,
# and the sort order), so the ordinal is composite: record * STRIDE + block.
#
# Multi-block records are rare but real — 38 in 45,955 across the live fleet,
# including ("text","tool_use","tool_use"), i.e. exactly the
# parallel-tool-call case this feature exists to show. Keying on the record
# alone would drop every block after the first, which is the interesting half.
#
# STRIDE is a hard ceiling on blocks-per-record, so it is set far above any
# plausible fan-out (observed max: 3) rather than snugly. Overflow clamps to the
# last slot rather than bleeding into the next record's space — a collision
# inside one record loses a block; a collision ACROSS records would interleave
# two records' rows and corrupt the ordering the client pages on.
BLOCK_STRIDE = 64


def compose_index(record: int, block: int = 0) -> int:
    """The composite transcript ordinal for block `block` of record `record`."""
    return record * BLOCK_STRIDE + min(block, BLOCK_STRIDE - 1)


def end_index(record_count: int) -> int:
    """The highest ordinal a transcript of `record_count` records can hold — the
    "stream forward only, no history" marker for a first attach with no server
    marker to resume from."""
    return compose_index(max(record_count - 1, 0), BLOCK_STRIDE - 1)


# Tool payloads are the one part of a transcript that is routinely enormous: a
# Read of a large file, a Write's full body, a Bash dump. They flow to a phone
# over a websocket and into a JSONField, so they are capped HERE — at the
# producer, before the wire — rather than anywhere downstream.
TOOL_TEXT_MAX = 8_000       # a tool RESULT body
TOOL_INPUT_STR_MAX = 4_000  # any single string inside a tool's input
TOOL_INPUT_JSON_MAX = 16_000


def scrub(text: str) -> str:
    """Drop NUL bytes. Postgres rejects them outright in text and jsonb columns.

    A tool result is raw bytes from whatever the tool touched, so `Read` on a
    compressed or binary file puts one straight into the stream (one row in 683 on labs).
    The write is a single transaction, so ONE such
    row 500s the whole batch — the session's history never rebuilds and the
    runner retries it every tick forever. Only NUL is stripped: every other
    control character is legal in Postgres text and is real transcript content.
    """
    return text.replace("\x00", "") if "\x00" in text else text


def _truncate(text: str, limit: int) -> str:
    text = scrub(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


#: How deep a tool input is kept before a branch becomes "…". The size is already
#: bounded by TOOL_INPUT_STR_MAX per string and TOOL_INPUT_JSON_MAX overall; depth
#: only guards against pathological nesting. A depth of 6 would elide ordinary MCP calls:
#: an MCP Apps View re-reads its tool input from this copy, and Labs' coaching card gets
#: picture.params.topics as ["…","…","…"] (depth 7), which it cannot use if elided.
TOOL_INPUT_MAX_DEPTH = 32


def _truncate_input(value, depth: int = 0):
    """Recursively cap the string leaves of a tool input. Structure is preserved
    (the UI renders the input as JSON, and a shape with elided values still tells
    you what the call did); only the bulk goes."""
    if depth > TOOL_INPUT_MAX_DEPTH:
        return "…"
    if isinstance(value, str):
        return _truncate(value, TOOL_INPUT_STR_MAX)  # _truncate scrubs NUL
    if isinstance(value, dict):
        return {k: _truncate_input(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_input(v, depth + 1) for v in value]
    return value


def _tool_input(raw) -> dict:
    """A tool_use's input, capped. A pathological input (many large strings, each
    individually under the leaf cap) degrades to a preview rather than shipping
    megabytes: better a legible summary than a row nothing will render."""
    trimmed = _truncate_input(raw if isinstance(raw, dict) else {"value": raw})
    try:
        encoded = json.dumps(trimmed)
    except (TypeError, ValueError):
        return {"_unserializable": True}
    if len(encoded) > TOOL_INPUT_JSON_MAX:
        return {"_truncated": True, "preview": encoded[:2_000]}
    return trimmed


def _tool_result_text(content) -> str:
    """A tool_result's body as display text.

    The content is a bare string ~70% of the time and a block list otherwise
    (text, image, tool_reference — all three occur live). Non-text blocks become
    a short marker so the row still renders and, more importantly, still PAIRS:
    an image-only result that emitted nothing would leave its tool_use stuck
    showing "running…" forever. A `resource_link` is the exception when the result
    has text too: the link is kept whole beside the text (`tool_result_links`), and
    a marker glued onto a JSON body would only stop a View parsing it.
    """
    if isinstance(content, str):
        return _truncate(content.strip(), TOOL_TEXT_MAX)
    if not isinstance(content, list):
        return ""
    has_text = any(isinstance(b, dict) and b.get("type") == "text" and b.get("text") for b in content)
    parts: list[str] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif b.get("type") == "tool_reference":
            parts.append(f"[tool_reference: {b.get('tool_name', '')}]")
        elif b.get("type") == RESOURCE_LINK and has_text:
            continue
        else:
            parts.append(f"[{b.get('type', 'block')}]")
    return _truncate("".join(parts).strip(), TOOL_TEXT_MAX)


# --- resource links: a host's address for a result it keeps -----------------------
#
# A host's tool may answer with facts plus an MCP `resource_link` naming a result the
# HOST keeps (the host-held-results design); the person's View reads the rows back
# through it. The body is cut at TOOL_TEXT_MAX above, and a realistic answer's facts are
# bigger than that, so a link inside the text (a gateway answer is JSON) or as its own
# block was lost to the cut. Links are therefore pulled out of the RAW result first and
# kept whole, under `content["resource_links"]`. This is extraction, not trust: the
# server checks each one (`canopy_sdk.resources.validate_links`) before a View or a
# sensitive conversation's row uses it.

RESOURCE_LINK = "resource_link"
#: The most links kept off one result, and the members kept of each.
TOOL_LINKS_MAX = 10
#: The URI bound is the SDK's (`canopy_sdk.resources.MAX_URI_LENGTH`): this package is
#: dependency-free, so it is restated, not imported. The server checks the rest.
_LINK_FIELDS = (("uri", 256), ("name", 200), ("mimeType", 100))
#: The most text parsed looking for links (a gateway answer is one JSON text block).
_LINK_PARSE_MAX = 4 * 1024 * 1024
_LINK_DEPTH_MAX = 8


def _link(block: dict) -> dict | None:
    out: dict = {"type": RESOURCE_LINK}
    for key, limit in _LINK_FIELDS:
        value = block.get(key, block.get("mime_type") if key == "mimeType" else None)
        if not isinstance(value, str) or not value or len(value) > limit:
            return None
        out[key] = scrub(value)
    return out


def tool_result_links(content) -> list[dict]:
    """The `resource_link`s in a raw tool result, before any cut: the host's own content
    blocks (an MCP server attached directly), and those inside a JSON text body (canopy's
    `site_call` answer, `{site, tool, is_error, links, content, structured}`). In order,
    de-duplicated by URI, at most TOOL_LINKS_MAX; [] for a result with none."""
    out: list[dict] = []
    seen: set[str] = set()

    def walk(value, depth: int) -> None:
        if depth > _LINK_DEPTH_MAX or len(out) >= TOOL_LINKS_MAX:
            return
        if isinstance(value, str):
            head = value.lstrip()[:1]
            if head not in ("{", "[") or len(value) > _LINK_PARSE_MAX:
                return
            try:
                value = json.loads(value)
            except ValueError:
                return
            walk(value, depth + 1)
        elif isinstance(value, list):
            for item in value[:500]:
                walk(item, depth + 1)
        elif isinstance(value, dict):
            if value.get("type") == RESOURCE_LINK:
                link = _link(value)
                if link is not None and link["uri"] not in seen and len(out) < TOOL_LINKS_MAX:
                    seen.add(link["uri"])
                    out.append(link)
            elif value.get("type") == "text":
                walk(value.get("text"), depth + 1)
            else:
                for key in ("links", "content"):
                    if isinstance(value.get(key), (list, str)):
                        walk(value[key], depth + 1)

    walk(content, 0)
    return out


def tool_result_content(tool_use_id, is_error: bool, raw) -> dict:
    """A tool_result row's structured fields: which call, whether it failed, and the
    host's resource links found in `raw` (`tool_result_links`), when there are any."""
    out: dict = {"tool_use_id": tool_use_id or "", "is_error": bool(is_error)}
    links = tool_result_links(raw)
    if links:
        out["resource_links"] = links
    return out


#: The structural fields Claude Code stamps on a `type: "user"` record that say
#: whether a PERSON wrote it — kept, under these short names, so the server can
#: tell a typed prompt from everything else that lands on the human's side of a
#: transcript. Over 9,600 user text records on three accounts,
#: a slash command's or skill's injected body is `isMeta` (a skill
#: body also carries `sourceToolUseID`, the Skill call that loaded it); an
#: agent's own `ScheduleWakeup`/cron prompt, a peer session's message and the
#: usage-limit auto-continue are `isMeta` + `promptSource: "system"`; a
#: compaction summary is `isCompactSummary`; a subagent's own records are
#: `isSidechain`. None of these is visible in the text with any reliability.
_RECORD_FLAGS = (
    ("isMeta", "meta"),
    ("isSidechain", "sidechain"),
    ("isCompactSummary", "compact_summary"),
    ("sourceToolUseID", "source_tool_use_id"),
    ("promptSource", "prompt_source"),
    ("turnOrigin", "turn_origin"),
    # When it was written: a row can reach the server days later.
    ("timestamp", "at"),
)


def record_flags(rec: dict) -> dict:
    """The provenance fields of a user record, by their short names — only the
    ones it carries, so an ordinary typed prompt from an older Claude Code is
    `{}`. Stored on every user TEXT row as `content["record"]`; the key's mere
    presence says "this row was shipped by a runner that captures provenance",
    which is what lets a reader trust an empty dict as "typed" rather than
    falling back to guessing."""
    out: dict = {}
    for raw, name in _RECORD_FLAGS:
        value = rec.get(raw)
        if value in (None, False, ""):
            continue
        out[name] = value if isinstance(value, (bool, str)) else str(value)
    return out


def is_resume_placeholder(rec: dict) -> bool:
    """Is this the line Claude Code writes itself when it resumes a session that was cut off
    before it answered? It fills the gap before the next prompt, so drawn as a row it reads as
    the agent's answer to the message that was cut off. Its model says who wrote it: a model
    that writes the same words is still talking."""
    message = rec.get("message")
    return (rec.get("type") == "assistant" and isinstance(message, dict) and message.get("model") == "<synthetic>"
            and assistant_text(message.get("content")).strip() == "No response requested.")


def rows_for_record(rec: dict) -> list[dict]:
    """The chat rows one transcript record contributes, as
    [{"block","role","text","content"}] in block order.

    `content` is the row's STRUCTURED fields (empty for plain assistant text) —
    the tool-call identity the UI pairs and renders on, and for a user text row
    the record's provenance (`record_flags`). `text` is its plaintext.
    """
    kind = rec.get("type")
    if kind == "attachment":
        return _rows_for_queued_prompt(rec)
    if kind not in ("user", "assistant") or is_resume_placeholder(rec):
        return []
    rows = _rows_for_record(kind, rec)
    if kind == "assistant" and rec.get("isApiErrorMessage"):
        # Claude Code's own error notice (a cap, a dead login, a 500), written as
        # an assistant record. Said so on the row, or the chat draws the CLI's
        # "Not logged in · Please run /login" as the agent's answer.
        from .signed_out import signed_out_in_record  # noqa: PLC0415

        flag = {"api_error": str(rec.get("error") or "api_error")}
        if signed_out_in_record(rec):
            flag["signed_out"] = True
        for row in rows:
            if row["role"] == "assistant":
                row["content"] = {**row["content"], **flag}
    if kind == "user":
        flags = record_flags(rec)
        for row in rows:
            if row["role"] == "user":
                row["content"] = {**row["content"], "record": flags}
    if kind == "assistant" and rows:
        # How full the context window was for this call, on the record's LAST
        # row only (one per model call, however many blocks it wrote) — so the
        # chat can say "62% context" from the newest row that carries it.
        window = record_window(rec)
        if window:
            rows[-1]["content"] = {**rows[-1]["content"], "usage": window}
    return rows


def _rows_for_queued_prompt(rec: dict) -> list[dict]:
    """A person's message Claude Code took MID-TURN, as the user row it is.

    Typed into a busy session, a message is queued and then handed to the model
    as a `queued_command` ATTACHMENT record, never as a `type: "user"` record
    (once the turn has ended it arrives as an ordinary user prompt instead, so
    the two never both appear). Without this the words never reached the
    transcript: the server could not link the row to its Turn, so the chat kept
    the send at "sending to agent…" for the whole turn the agent spent working on
    it, then dropped it from the conversation when the turn ended — or called a
    stopped one "never read" when the model had read it.

    Only a person's prompt: the same queue carries Claude Code's own
    background-task notices (`commandMode: "task-notification"`)."""
    att = rec.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return []
    if att.get("commandMode") != "prompt" or (att.get("origin") or {}).get("kind") != "human":
        return []
    prompt = att.get("prompt")
    text = scrub(user_text(prompt) if isinstance(prompt, (str, list)) else "")
    if not text:
        return []
    return [{"block": 0, "role": "user", "text": text,
             "content": {"record": {"turn_origin": "human", "queued": True,
                                    **({"at": str(rec["timestamp"])} if rec.get("timestamp") else {})}}}]


def record_window(rec: dict) -> dict:
    """How much context one main-conversation model call carried, as
    {"context_tokens", "model"}, or {} when the record cannot say.

    `context_tokens` is the PROMPT the call sent — `input_tokens` plus both
    cache counts (`cache_read_input_tokens`, `cache_creation_input_tokens`),
    which is what fills the window; the call's own output is not in it yet. A
    subagent's call (`isSidechain`) runs in a context of its own and says
    nothing about this one; Claude Code's `<synthetic>` notices made no call.
    Built on `record_usage`, the one reader of `message.usage`."""
    if rec.get("isSidechain"):
        return {}
    used = record_usage(rec)
    if not used:
        return {}
    tokens = used["input_tokens"] + used["cache_read_tokens"] + used["cache_creation_tokens"]
    if tokens <= 0:
        return {}
    return {"context_tokens": tokens, "model": used["model"]}


def _rows_for_record(kind: str, rec: dict) -> list[dict]:
    msg = rec.get("message")
    content = msg.get("content", "") if isinstance(msg, dict) else ""

    # A bare-string content is always a single plain message at block 0.
    if not isinstance(content, list):
        text = scrub(user_text(content) if kind == "user" else assistant_text(content))
        return [{"block": 0, "role": kind, "text": text, "content": {}}] if text else []

    # Overflow can only happen if a record ever carries more blocks than the
    # stride allows (it never has — observed max is 3). Reserve the last slot for
    # a marker rather than letting the extras pile onto one ordinal, where
    # get_or_create would keep the first and drop the rest with no trace.
    if len(content) > BLOCK_STRIDE:
        kept, dropped = content[: BLOCK_STRIDE - 1], len(content) - (BLOCK_STRIDE - 1)
        rows = _rows_for_blocks(kind, kept)
        rows.append({
            "block": BLOCK_STRIDE - 1, "role": kind,
            "text": f"[{dropped} further blocks in this record were not recorded]",
            "content": {"_overflow": dropped},
        })
        return rows
    return _rows_for_blocks(kind, content)


def _rows_for_blocks(kind: str, content: list) -> list[dict]:
    rows: list[dict] = []
    for b_i, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = scrub(str(block.get("text", "")).strip())
            if text:
                rows.append({"block": b_i, "role": kind, "text": text, "content": {}})
        elif btype == "tool_use":
            rows.append({
                "block": b_i, "role": "tool_use", "text": "",
                "content": {
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": _tool_input(block.get("input")),
                },
            })
        elif btype == "tool_result":
            rows.append({
                "block": b_i, "role": "tool_result",
                "text": _tool_result_text(block.get("content")),
                "content": tool_result_content(block.get("tool_use_id", ""),
                                               bool(block.get("is_error", False)),
                                               block.get("content")),
            })
        elif kind == "assistant" and (said := scrub(spoken_text(block).strip())):
            # Narration: prose between tool calls, sent as a thinking block.
            rows.append({"block": b_i, "role": kind, "text": said, "content": {}})
        # reasoning / image / anything else: not a chat row (yet). It still
        # occupies its block ordinal, so adding one later re-keys nothing.
    return rows


def conversational_messages(
    records: list[dict], since: int, *, record_offset: int = 0
) -> list[dict]:
    """Conversational rows after `since`, chronological, as
    {"index","role","text","content"}.

    `index` is the composite transcript ordinal (see `compose_index`) — stable,
    append-only, and derived purely from position in the file. It is the identity
    the server keys Message.turn_index on for a runner session, which is what
    makes the live stream, catch-up, and backfill idempotent against each other.

    Emits user/assistant text plus tool_use/tool_result rows; other block types
    and non-conversational records consume their ordinal without emitting.
    `record_offset` shifts the record ordinal for a caller reading an incremental
    batch (its records start partway through the file). Pass since=-1 for
    everything.
    """
    out: list[dict] = []
    for i, rec in enumerate(records):
        context = record_context(rec)
        for row in rows_for_record(rec):
            index = compose_index(i + record_offset, row["block"])
            if index <= since:
                continue
            out.append({
                "index": index, "role": row["role"],
                "text": row["text"], "content": row["content"], **context,
            })
    return out


def record_usage(rec: dict) -> dict:
    """What one assistant record's model call spent, as {"message_id", "model",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    "cache_1h_tokens" (the part of the cache writes kept an hour, which costs more),
    "web_searches", "fast", "at"}, or {} for anything else. `at` is the record's own timestamp, so a report
    sent long after the call still counts on the day it happened. THE reader of a
    record's `message.usage`: the box's usage report (`usage_scan`) is built on it.
    Claude Code's
    `<synthetic>` messages (its own notices) spent nothing and are skipped."""
    msg = rec.get("message") if rec.get("type") == "assistant" else None
    if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
        return {}
    if msg.get("model") == "<synthetic>":
        return {}
    u = msg["usage"]

    def n(key: str, within: str = "") -> int:
        held = u.get(within) if within else u
        try:
            return int(held.get(key) or 0) if isinstance(held, dict) else 0
        except (TypeError, ValueError):
            return 0

    return {
        "message_id": str(msg.get("id") or ""), "model": str(msg.get("model") or ""),
        "input_tokens": n("input_tokens"), "output_tokens": n("output_tokens"),
        "cache_read_tokens": n("cache_read_input_tokens"),
        "cache_creation_tokens": n("cache_creation_input_tokens"),
        "cache_1h_tokens": n("ephemeral_1h_input_tokens", "cache_creation"),
        "web_searches": n("web_search_requests", "server_tool_use"), "fast": u.get("speed") == "fast",
        "at": str(rec.get("timestamp") or ""),
    }


def record_context(rec: dict) -> dict:
    """The record's working directory and git branch, as {"cwd", "git_branch"}
    (each only when present).

    Claude Code stamps both on every record, so they change mid-session — a long
    session `cd`s into other checkouts and opens branch after branch. The server
    folds them into Session.activity ("which sessions worked on repo X / branch
    Y?"); they ride beside a row, never inside its stored content.
    """
    out = {}
    cwd, branch = rec.get("cwd"), rec.get("gitBranch")
    if isinstance(cwd, str) and cwd:
        out["cwd"] = cwd
    if isinstance(branch, str) and branch:
        out["git_branch"] = branch
    return out


def stream_event(row: dict) -> dict:
    """A conversational row as a live `session-stream` event. seq == index (the
    composite transcript ordinal). The ONE builder, shared by both runners, so a
    field added to the wire cannot reach one fleet half and not the other."""
    event = {"kind": row["role"], "seq": row["index"], "index": row["index"],
             "payload": row_payload(row)}
    for key in ("cwd", "git_branch"):
        if row.get(key):
            event[key] = row[key]
    return event


def row_payload(row: dict) -> dict:
    """The wire/stored payload for a row: its structured content plus its text.

    ONE shape for every hop — the live WS frame's `block`, the persisted
    Message.content, and the backfill payload are all this dict, so the client
    reads the same keys whether a row arrived live or was loaded from history.
    """
    return {**(row.get("content") or {}), "text": row.get("text", "")}


def hands_back_to_human(rec: dict) -> bool:
    """True when this record ENDS the agent's turn — the floor is back with the human.

    Claude Code stamps every assistant record with the API's `stop_reason`.
    "tool_use" means "I'm calling a tool and will continue after its result"; every
    other terminal value ("end_turn", "stop_sequence", "max_tokens", a refusal)
    means the model stopped and is waiting on a person. That distinction is the ONLY
    completion signal immune to how long a tool takes, which is what makes it the
    right one: silence means a tool is running, never that the turn is over.

    A missing/None stop_reason is NOT an ending — a writer that omits the field
    leaves us on the idle backstop rather than ending the turn on every record.
    """
    if rec.get("type") != "assistant":
        return False
    msg = rec.get("message")
    reason = msg.get("stop_reason") if isinstance(msg, dict) else None
    return isinstance(reason, str) and reason != "tool_use"


# Backstops, in PUMP TICKS (one per runner loop iteration, ~5s at the default
# poll_seconds) — deliberately counted in ticks, not wall-clock, so the state
# machine stays deterministic under an injected clock.
#
# IDLE_TICKS is "the transcript produced NOTHING for this long", not "the agent is
# thinking": it exists only for a writer that never stamps a stop_reason, and for a
# session whose injection silently never landed. It must stay far longer than any
# plausible tool call (the old 3s is what broke this) while staying under the
# server's 900s turn lease... which the heartbeat renews for as long as we report
# the turn as active, so the real ceiling is "before a human gives up".
IDLE_TICKS = 180          # ~15 min of a completely silent transcript
MAX_TICKS = 2880          # ~4 h total, so a wedged bridge can't hold a session forever


def rows_to_ship(all_rows: list[dict], *, first_held, last_held) -> list[dict]:
    """Which of a transcript's rows a server still needs, given the bounds of what
    it already holds.

    Ships the WHOLE history when the server does not hold the transcript's first
    row, and only what is newer than `last_held` otherwise. The distinction is the
    point: rows can only ever be appended above the high-water mark, so a session
    whose beginning was never captured cannot repair itself by streaming — a session
    pinned at 8.6% would stay there indefinitely.

    Erring toward re-shipping is free: the server keys on the transcript ordinal,
    so a row it already holds costs an existence check and no write. Lives here, in
    the library BOTH runners share, because the laptop and the cloud box each
    implement this loop and a divergence means one fleet half silently keeps the
    old 16%-complete behaviour.
    """
    if not all_rows:
        return []
    if first_held is None or int(first_held) > int(all_rows[0]["index"]):
        return all_rows
    if last_held is None:
        return all_rows
    return [r for r in all_rows if int(r["index"]) > int(last_held)]
