# What canopy works around in Claude Code

Claude Code and its ACP adapter update themselves under canopy (`claude` is not pinned:
[upgrading-the-runner-stack.md](../runbooks/upgrading-the-runner-stack.md)). Code here that exists only because of how
they behave can become useless, or wrong, without anything failing. This is the list, and Ada checks it every month.

**Add a row in the PR that adds a workaround**: anything whose reason is "Claude Code does X".

| What canopy does | Because Claude Code or the adapter | Where | Check it | Last confirmed |
|---|---|---|---|---|
| Sends a held delete back to the agent before asking a person | asks about a delete it cannot read, even in bypass; runs the same delete with a full path | `runner/canopy_acp/canopy_acp/held_delete_hook.py` | `test_adapter_contract.py`, the three `delete` tests | 2.1.358, adapter 0.119.2 |
| Gives the reason through a hook, not the ACP answer | always tells the agent "User refused permission to run tool" on an ACP "no", and sends no reason with the prompt | same | read the adapter's `permissions/effects.js` (`deny`) and `presentation.js` | adapter 0.119.2 |
| Answers yes to every Claude artifact prompt | asks about many artifact calls even in bypass | `canopy_acp/client.py` `ALWAYS_ALLOWED_SERVERS` | with that rule off, does a shared-artifact read still ask? | not re-checked since added |
| Turns artifacts on in each session | leaves them out of an Agent SDK session unless asked | `canopy_acp/client.py` `artifacts_env` | runbook, "The artifacts probe" | not re-checked since added |
| Writes file rules as `Edit(path)`, never `Write(path)` | ignores a `Write(path)` rule | `runner/canopy_runner/canopy_runner/native_permissions.py` | a `Write(path)` deny: does Write still write there? | 2.1.287 |
| Names denied MCP servers in `deniedMcpServers` as well | starts a server whose tools are all denied | same | does a denied server's process still start? | 2.1.287 |
| Strips every plugin but canopy's from a lean page turn | loads 60-85k tokens before the first message otherwise | `runner/ec2/cloud_runner.py` `_lean_session_meta` | compare first-message tokens with and without it | 2.1.330, adapter 0.109.1 |
| Reads a question dialog off the terminal and presses the answer | shows it only as drawn text on a laptop, and redraws it without notice | `runner/canopy_runner/canopy_runner/menu.py` | `test_live_dialog.py`, nightly in `live-dialog.yml` | 2.1.358 |
| Reads the folder-trust dialog and offers Yes | asks before the first turn in an untrusted folder | `runner/canopy_runner/canopy_runner/claude_trust.py`, `startup_watch.py` | their docstrings name the exact checks and wording | 2.1.332 to 2.1.350 |
| Folds the reply a Stop hook sent back | writes the hook's words as a user record, "Stop hook feedback:", right after the reply, one record for each hook; before them "[<command>]: " for exit code 2 and "[<prompt>]: " for a prompt hook | `packages/canopy_transcript/canopy_transcript/noise.py` `STOP_HOOK_MARKER`, `_CHECK_CODES` | a Stop hook that blocks once: is that record still there, with those words? | 2.1.358 |

## The monthly check

1. Find rows this list is missing: search this repo and `canopy` for notes such as "measured on 2.1", "verified
   against claude-agent-acp" and "Claude Code does not". Add what rests on harness behaviour.
2. Run the contract test on the versions the fleet runs now (the runbook has the command), and do each row's check. Test
   against the real program with a scripted model, in a throwaway folder; never test a delete on a real path.
3. For each row: **still needed** → update "Last confirmed". **No longer needed** → remove the workaround and its row in
   one PR. **Changed** → fix it. "Could not check" is written as that, never as confirmed.
4. Look at what is new in Claude Code since the last check: something may now do a job canopy does by hand.
