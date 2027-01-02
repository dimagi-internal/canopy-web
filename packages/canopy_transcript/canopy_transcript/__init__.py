"""The Claude Code transcript core, shared by the server and both runners.

Re-exports the names consumers actually use so a caller writes
`from canopy_transcript import conversational_messages` rather than reaching
into a submodule.
"""
from .batching import TRANSCRIPT_BATCH_MAX_BYTES, chunk_raw_lines, chunk_rows
from .hooks import (
    ACTIVITY_EVENTS,
    TURN_END_EVENTS,
    FORWARDED_EVENTS,
    STATUS_COMPLETE,
    STATUS_PENDING,
    activity_for_hook,
    events_for_hook,
    rows_for_hook,
)
from .paths import (
    CLAUDE_SESSION_PREFIX,
    transcript_for_key,
    transcript_for_session_id,
    emdash_task_candidates,
    encode_project_dir,
    parse_emdash_worktree,
    resolve_cli_transcript,
    resolve_emdash_transcript,
)
from .narration import is_narration, spoken_text
from .noise import SYSTEM_NOISE_PREFIXES, checks_that_sent_back, is_reply_sent_back, is_system_noise
from .questions import (
    ASK_TOOL,
    PERMISSION_YES,
    hook_retires_menu,
    hook_settles_permission,
    marker_from_hook,
    menu_from_hook,
    menu_from_permission_request,
    pending_question,
    stamp_observed,
    turn_ended_in_api_error,
    turn_ended_in_interrupt,
    turn_ended_without_stop,
)
from .records import read_records, read_tail_records
from .usage_scan import repo_for_cwd, scan as scan_usage, send_report as send_usage_report, session_usage
from .rows import (
    BLOCK_STRIDE,
    TOOL_INPUT_JSON_MAX,
    TOOL_INPUT_STR_MAX,
    TOOL_TEXT_MAX,
    assistant_text,
    compose_index,
    conversational_messages,
    end_index,
    is_resume_placeholder,
    record_context,
    record_flags,
    record_usage,
    record_window,
    row_payload,
    rows_for_record,
    rows_to_ship,
    scrub,
    stream_event,
    tool_result_content,
    tool_result_links,
    user_text,
)
from .signed_out import (
    SIGNED_OUT_NOTE,
    answered_at_transcript_end,
    is_auth_required,
    signed_out_at_transcript_end,
    signed_out_in_record,
)
from .subagents import summarize_subagents
from .tail import TailReader

__all__ = [
    "CLAUDE_SESSION_PREFIX", "transcript_for_key", "transcript_for_session_id",
    "repo_for_cwd", "scan_usage", "send_usage_report", "session_usage",
    "record_usage",
    "record_window",
    "is_narration", "spoken_text",
    "ACTIVITY_EVENTS", "TURN_END_EVENTS", "ASK_TOOL", "BLOCK_STRIDE", "FORWARDED_EVENTS",
    "STATUS_COMPLETE", "STATUS_PENDING", "pending_question", "hook_retires_menu",
    "PERMISSION_YES", "menu_from_hook", "menu_from_permission_request", "hook_settles_permission",
    "marker_from_hook", "stamp_observed",
    "turn_ended_in_api_error", "turn_ended_in_interrupt", "turn_ended_without_stop",
    "read_tail_records",
    "SYSTEM_NOISE_PREFIXES", "checks_that_sent_back", "is_reply_sent_back", "is_system_noise",
    "TOOL_INPUT_JSON_MAX", "TOOL_INPUT_STR_MAX", "TOOL_TEXT_MAX",
    "TRANSCRIPT_BATCH_MAX_BYTES", "TailReader", "summarize_subagents", "assistant_text", "chunk_raw_lines",
    "chunk_rows", "compose_index", "conversational_messages", "encode_project_dir",
    "end_index", "record_context", "record_flags", "rows_to_ship", "stream_event",
    "activity_for_hook", "emdash_task_candidates", "events_for_hook", "parse_emdash_worktree",
    "read_records", "resolve_cli_transcript",
    "resolve_emdash_transcript", "rows_for_hook",
    "is_resume_placeholder", "row_payload", "rows_for_record", "scrub", "tool_result_content", "tool_result_links", "user_text",
    "SIGNED_OUT_NOTE", "answered_at_transcript_end", "is_auth_required",
    "signed_out_at_transcript_end", "signed_out_in_record",
]
