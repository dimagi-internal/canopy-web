# A turn from start to end

Start here to follow one turn through the code. Each step names where it happens and what must stay true; the subject's
own doc has the rest. A turn's page shows its ledger (`TurnEvent`), which records most of these steps.

## The steps

| # | Step | Where | Must stay true |
|---|---|---|---|
| 1 | **Queue** | `apps/harness/services.py::enqueue_turn` | Exactly one target: an agent, a project or a chat session. Who asked is stamped here (`apps/harness/provenance.py`), never worked out later. Queued turns stack; only running ones exclude each other |
| 2 | **Choose a runner** | `apps/harness/claim.py::claim_next_turn` | A runner asks for work; it is never handed any. Every rule of who may take what is in [runner-routing.md](runner-routing.md) |
| 3 | **Claim** | the same function; over the socket (`apps/realtime/consumers.py`) or REST (`apps/harness/api_runners_protocol.py`) | The turn gets a lease, which the runner's heartbeats renew |
| 4 | **Prepare** | cloud: `runner/ec2/cloud_runner.py::_start_turn`, then `_run_turn` on its own thread | The caller envelope, the turn's logins and the agent's secrets are made for this turn and removed after it ([access-turn-context.md](access-turn-context.md), [runner-credentials.md](runner-credentials.md)) |
| 5 | **Run** | cloud: `execute_prompt`, which picks the executor (ACP or `claude -p`) and moves to the next Claude login on a usage cap | Whose Unix user it runs as is decided once, before anything is made for it (`_runs_as_own_user`; `docs/runbooks/turn-users.md`) |
| 6 | **Report** | events to the ledger; a chat's rows to `session-stream` | The ledger is a live view. The rows are the record |
| 7 | **Finish** | cloud: `_post_finish`; server: `apps/harness/runner_protocol.py::finish`, then `services.finish_turn` | A finish names the claim it is for (`claimed_at`, as the claim gave it) and changes nothing on any other: 409, and the runner drops it. The turn's logins are revoked, and it ends or goes back to the queue |
| 8 | **Close** | `apps/harness/turn_close.py::close_turn` | The one way to a terminal status: a guarded UPDATE plus every hook an ending owes. Never write a terminal status anywhere else |

Statuses are `Turn.STATUS_CHOICES` (`apps/harness/models/turn.py`), split into `Turn.TERMINAL` and
`Turn.NON_TERMINAL`.

## When it does not go straight through

- **Back in the queue.** `finish_turn` queues a turn again instead of ending it when it never really ran, such as a
  message that could not be delivered into a running turn. Its comments name each case.
- **The runner went away.** Its lease lapses and `claim.sweep_expired_leases` closes the turn `lost`, or `cancelled` if a
  stop had been asked for, with a note saying what the runner was doing (`lease_lapse_note`). A turn on a fleet machine
  that died may be queued again (`fleets.requeue_lost`).
- **The runner updated.** The turn keeps running and the new daemon adopts it: [runner-updates.md](runner-updates.md).
- **canopy-web could not be reached at the end.** The runner keeps the finish on disk and sends it again, after a
  restart too, while its heartbeat renews the turn's lease: a cloud runner for 6 hours (`_retry_pending_finishes`), a
  laptop for 24 (`runner/canopy_runner/canopy_runner/finish_outbox.py`). Sent twice, it changes nothing more.
- **It failed for no expected reason.** The failure is grouped and given to the debugging agent
  (`apps/harness/auto_debug.py`).

## What differs on a laptop

`runner/canopy_runner/canopy_runner/execute.py` hands the prompt to a session in the desktop app. **An agent's turn is
done as soon as that session has it**, not when the work ends, so its canopy login belongs to the session
(`TurnAgentToken.session`) and outlives the turn. Never read `done` on such a turn as "the work is finished".

## Looking into one turn

| Question | Where |
|---|---|
| Who asked, and what may the turn do for them? | `who_is_asking`; the turn's `provenance` |
| Why has nobody taken it? | `turn_reach` ([runner-routing.md](runner-routing.md)); `waiting` lines in its ledger |
| What did the runner do with it? | `lifecycle` lines in its ledger; on the machine, `turn-lifecycle` lines in `journalctl -u 'canopy-runner@*'` |
| Which credentials were read for it? | `AgentCredentialRead`, by turn |
| Which keys, AWS sessions and units did root give it on its machine? | `scripts/logs.py broker <turn id>` |
| What did canopy-web log? | `scripts/logs.py` ([logging.md](logging.md)) |
