# Runners: delivering a message into a live session, and debugging one that did not land

A turn for a conversation that already has a session on a laptop (emdash) is not a new
Claude Code process: the runner TYPES the turn's prompt into that session's input box and
then checks that it arrived. This page is how that works, what the runner records, and how
an admin (or the auto-debugger) decides what happened with metadata alone, without reading
anyone's conversation. Start in the code at `runner/canopy_runner/canopy_runner/execute.py`
(`_deliver_to_existing` and the functions after it), `delivery.py` (the pure rules) and
`transcript_follow.py` (the verifier's reader).

**See also:** [runners.md](runners.md), [runner-routing.md](runner-routing.md),
[alerts.md](alerts.md) (the `turn_failure` alert), `apps/harness/auto_debug.py` (the
debugger's prompt).

## How a send is confirmed

1. **Before typing**, the runner opens a verifier on the session's transcript, positioned at
   its end (`_open_verifier`). The transcript is resolved through emdash's database
   (`transcript.resolve_transcript`: the newest conversation of the task that has a Claude
   session id), falling back to the path convention.
2. **It types and presses Enter** through the emdash sidecar (`cdp_control.open_and_send`),
   then posts `delivery_snapshot`: what the input box held right after (`found`, `running`).
3. **It waits up to `delivery.CONFIRM_TIMEOUT`** for a new prompt record in the
   transcript (`delivery.confirm`). A prompt record is a `user` record a person could have
   typed, or a `queue-operation` `enqueue` record: Claude Code writes that one AT ONCE when a
   message is typed into a busy session and queued. So a queued message counts as delivered
   immediately; "busy" alone never explains a missing record.
4. **The verifier follows the session** if its transcript moves to a new file after the send
   (emdash re-creates the task, `/clear`, a resume): `FollowingReader` re-resolves the
   transcript every few seconds and reads the new file too, keeping only records stamped
   after the send. Every chat turn on a thread can type the same text
   (`/ace:turn --thread <id>`), so an older identical prompt never confirms this one.

## When it is not confirmed: the recovery ladder

`_recover_delivery` looks at the session (`cdp_control.read_composer`) and acts only on what
a look can prove (`delivery.recovery_action`). It never types a second copy into a session
that might hold the first.

| Look | Action | Event |
|---|---|---|
| input box holds our text | press Enter | `delivery_retry action=submit` |
| our text is on screen | believe it | `delivery_seen_on_screen landed=yes` |
| session busy | wait up to `execute.BUSY_WAIT_TIMEOUT` for idle, watching the transcript, then look again | `delivery_wait_idle` |
| empty, idle, no trace | retype once (after one last transcript check) | `delivery_retry action=retype` |
| anything else | leave it; the turn fails | `delivery_retry action=leave reason=<why>` |

A message that shows up during any of this is `delivery_late landed=yes` or
`delivery_recovered landed=yes`, and the turn goes on.

## The failure, and what each reason means

If recovery gives up, the turn fails with the note from `execute._not_received_note` plus ONE
sentence per reason (`execute._NOT_RECEIVED_CAUSES`), so each cause is its own failure
investigation. The note never says the message was lost or asks for a resend: the keystrokes
went out and the runner only could not see them land, and a false "lost" costs a duplicate.
The last event is `undelivered`:

| Field | Meaning |
|---|---|
| `reason` | why recovery gave up: a key of `execute._NOT_RECEIVED_CAUSES` |
| `landed` | the runner's verdict: `no` (the watched transcript was read throughout and never showed it), `unknown` (the session could not be read) |
| `transcript_grew_bytes`, `transcript_still_current`, `followed` | what the verifier saw of the transcript, sizes and yes/no only (`execute._transcript_evidence`) |

**Reading `landed=no` with the three transcript fields** (grew: bytes the watched file grew after the send; still current: the session's transcript still resolves to that file; followed: new files the verifier followed the session to):

| grew | still current | followed | What happened |
|---|---|---|---|
| > 0 | true | 0 | the session kept writing the watched file and no prompt or enqueue record came: **the message did not reach Claude Code**. The person checks the session, then resends. |
| 0 | true | 0 | the watched file got nothing while the session ran: it was writing a file the resolver does not name (a resolution defect in `transcript.resolve_transcript`), or it was stuck. `get_session_info` shows whether its next turn worked. |
| any | false | ≥ 1 | the session moved files; the verifier read the new one too and still found nothing: **lost**, as in the first row |
| any | false | 0 | the session moved and the verifier did not follow (a box without `transcript_follow.py`): **unknown, probably landed**. Check the session's later turns. |

`line`, `pre_line` and `screen_tail` (what the input box or screen held) are recorded for
the conversation's people and never copied anywhere else.

## Debugging one as an admin: everything is metadata

The chat ACL keeps a conversation's words with its people, so the turn's own routes return
404 to the debugger. What is left without them:

1. **The auto-debug prompt** (`auto_debug.render_prompt`) carries the result note, the
   failing runner's state, every delivery event's diagnostic fields (including the three
   transcript fields), the runner's lifecycle events, and the **earlier turns on the same
   session**: origin, status, created/started/finished, and the runner's own delivery note
   (`created session '…'` / `delivered to existing session '…'`; any other note is withheld).
2. **`get_session_info <session uuid>`** (MCP), only when the chat ACL lets you read the session:
   for a person's private session it is a 404, to an admin too. Every turn on the
   session, including the ones AFTER the failure, the runner binding (`transcript_id`,
   `reported_at`, `agent_status`) and the worktrees it ran in. Two worktree suffixes in
   `activity.cwds`, or two `created session` notes, mean the session was re-created: a new
   transcript file.
3. **`list_runner_sessions <runner id>`**: what else the box was running.

The questions those answer, in order:

- **Was the session busy with an earlier turn?** A runner turn finishes once its message is
  delivered, so the session can still be working on the previous message when the next one
  arrives. An earlier turn on the same session a few minutes before is the usual reason for
  `running=True` right after the send.
- **Was the person served anyway?** An agent command that re-reads its whole thread
  (`/ace:turn --thread <id>`) covers a dropped message on its next successful turn on that
  thread: name that turn and how long the person waited.
- **Did the runner watch the right file?** The table above.

Never resend or retype the original message from a debug turn: a duplicate is the failure
this whole path exists to prevent.
