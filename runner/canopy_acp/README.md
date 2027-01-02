# canopy_acp

Django-free [Agent Client Protocol](https://github.com/agentclientprotocol) (ACP)
client for canopy's runners.

It drives `@agentclientprotocol/claude-agent-acp`, which wraps
`@anthropic-ai/claude-agent-sdk`. The protocol specifies the tool-call
lifecycle (`tool_call` / `tool_call_update` with a status), streamed reply text
(`agent_message_chunk`), thinking (`agent_thought_chunk`), the todo list
(`plan`), tokens (`usage_update`), and the session title
(`session_info_update`).

## What's here

| module | job |
|---|---|
| `updates.py` | `session/update` → canopy's row shape, via a **sparse-patch reducer** |
| `client.py` | JSON-RPC/stdio transport to the adapter: prompt, cancel, steer, load |
| `turn.py` | `drive_turn`: one turn end to end — the loop BOTH runners run (cloud `run_acp`, laptop `claude-cli`) |
| `menus.py` | a permission or question request → the menu shape a person answers |
| `held_delete_hook.py` | a delete Claude Code holds back even in bypass goes back to the agent first |
| `model_call.py` | one plain model call for a host site, on the box's Claude login |

## The one thing to know

**`tool_call_update` is a patch, not a row.** A single `echo` arrives as five messages: the opener
carried a placeholder title (`"Terminal"`) and `status: pending`; the real title
arrived on the next; the output arrived on a message carrying *nothing else*;
and `status: completed` came only on the last.

So an absent field means **unchanged**, never **cleared**. Rendering any single
update as a row ships half-empty tool calls; taking a later update wholesale
erases the title. That is what `UpdateReducer` exists to prevent, and
`tests/test_updates.py` replays that exact recorded sequence.

## Rows are the existing contract

Rows produced here are interchangeable with
`canopy_transcript.rows_for_hook`'s, so the client renders one protocol whatever
produced it. They carry `index = -1` — live rows are a view overlay and are
never persisted. The durable record stays the transcript, which an ACP session
writes normally at `~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl`.

## Where it runs

The **cloud** runner, which has no emdash to supervise it, and a **laptop** whose
session runtime is `claude-cli`
([`runner/canopy_runner/README.md`](../canopy_runner/README.md#session-runtime-emdash-claude-desktop-or-claude-cli)).
A laptop on emdash or Claude desktop does not run turns over ACP: a
canopy-spawned session would be invisible to the app a person jumps in from.

## Tests

```bash
uv run --with pytest pytest -q
```
