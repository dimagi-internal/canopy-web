# Turning on the shared toolchain and per-agent turn users, one box and one agent at a time

Two box flags, both off by default (`docs/architecture/runners.md` § The turn broker, § The shared
toolchain):

- `RUNNER_SHARED_ENV=1`: root builds one read-only toolchain under `/opt/canopy-shared`, and the box's
  runners take their Claude Code, ACP adapter, uv and gog from it instead of their own copies.
- `RUNNER_TURN_USERS=1` (+ `RUNNER_TURN_USERS_AGENTS=<slug,...>`): an agent's turns run as a Linux user of
  that agent's own (`ct-<runner>-<agent>`), which sees only that agent's folders and none of the runner's
  secrets.

Each can be switched on for ONE runner from canopy-web instead (`PUT /api/harness/runners/{id}/box-features`,
`docs/architecture/runners.md` § Switching them on from canopy-web), with no shell on the box: root applies it
within a minute, runs the self check below itself, and the runner reports it as its `turn_users` and `shared_env`
checks (`GET /api/harness/runners/{id}`). That is the way to try it on one member of a fleet, where no agent has a
shell. For every machine of a fleet, new and replacement ones included, it is
`PUT /api/harness/runner-fleets/{id}/box-features` (same body); until that is set, a machine that joins runs
every turn the old way, whatever its siblings do. The stages below hold either way: in each, "add X to box.env" is that runner's box features instead,
and "run the self check" is reading its `turn_users` check.

Nothing here can stop a turn: a turn the broker refuses is relayed as the runner, exactly as with the flags
off. Still, it changes what every turn on a box runs with, so each step is a deploy: the owner's yes, one box,
one agent, checked before the next.

## What makes it safe to try

| Guard | Where |
|---|---|
| A refusal relays the turn as the runner, unchanged | `cloud_runner.RelayProc.spawn` |
| Only the agents named in `RUNNER_TURN_USERS_AGENTS` | `cloud_runner._turn_user_for` |
| Confined, sensitive-data and runner-login-folder turns stay the runner's | `cloud_runner._turn_user_attempt`, `turn_broker._op_spawn` |
| A locked runner's turn user reaches only its proxy, or the turn is refused | `turn_broker.sync_turn_egress` |
| No shared toolchain published: the runner's own tools, as before | `shared_env.current_gen` |
| A real probe turn on the box proves the isolation before any agent uses it | `turn_broker.py --self-check` |
| Every adopted folder can be put back | `turn_broker.py --release` |

## Stage 1: the shared toolchain, one box

1. Pick a box with no sensitive-data runner and at least 10 GB free (`df -h /`).
2. As root, add `RUNNER_SHARED_ENV=1` to `/etc/canopy-runner/box.env`, then
   `systemctl restart canopy-runners.service` (it runs `--setup-runners`, which installs the timer; the first
   build starts at once and takes a few minutes).
3. `journalctl -u canopy-shared-env.service -f` until it publishes, then:

   ```
   python3 /opt/canopy-runner/shared-env/shared_env.py --check   # PASS line: the generation and versions
   cat /opt/canopy-shared/status.json                             # "ok": true, browsers, no errors
   ```

4. Wait until no runner on the box has a turn in flight, then restart them so they take the new PATH:
   `systemctl restart 'canopy-runner@*'`. **A unit restart stops every running turn** (only a handoff carries
   them: `runner/ec2/README.md`, "What still stops turns"). To change a busy runner, switch the feature from
   canopy-web instead: the box hands a busy runner off and its turns keep running.
5. On each runner, as that runner's user: `command -v claude` is under `/opt/canopy-shared/current/tools/`,
   and the bootstrap log says `Claude Code … from the box's shared toolchain`.
6. Run one ordinary turn of any agent on the box and watch it finish. Leave the box a day; compare the runner
   checks on canopy-web and its turn failures with the day before.

**Back out:** remove the line, restart `canopy-runners.service` and the runners. The toolchain stays on disk,
unused; the runners' own copies were never removed.

## Stage 2: the turn broker's self check, same box

1. As root, add `RUNNER_TURN_USERS=1` and `RUNNER_TURN_USERS_AGENTS=turn-self-check` (the self check's own
   name, which no agent has: an EMPTY list means every agent), then `systemctl restart canopy-runners.service`.
   That installs the broker (and `acl`, if the box lacks `setfacl`) but routes no real turn to it.
2. For each runner on the box: `python3 /opt/canopy-runner/turn-broker/turn_broker.py --self-check <runner-id>`.
   It makes a throwaway agent folder and session, adopts them, runs a probe through the real spawn, reads
   what it found, and removes it all. **Every line must be PASS.** It checks, among others: the probe runs as
   its own user; sees the runner's paths; writes its home, session and clone; git works there; cannot see
   `/etc/canopy-runner`, the KMS broker, `~/.canopy`, another agent's clone or another home; sees the plugins
   read-only; sees every plugin marketplace (Claude Code loads none of a marketplace's plugins when its
   folder is missing: a turn once ran with only its own agent's plugin and no canopy hooks); can make every
   plugin's `~/.claude/plugins/data/<plugin>` (Claude Code makes it before a plugin's hooks and treats a hook
   it cannot start as allowed, so canopy's guards were once silently off); canopy's gating guard exits 2 on a
   refused command; Claude Code itself lists every installed plugin's skills (an agent's plugin whose
   marketplace folder held only its manifest once loaded as one with no skills, and no error); it cannot
   read another agent's adopted folders at their real path; it commits in a worktree made after the clone
   was adopted; its `/tmp` is kept for the conversation's next turn; has the shared
   toolchain; cannot reach instance metadata; on a locked runner reaches only its
   proxy; the runner reads what it wrote, its conversation file included (Claude Code
   makes it 0600, which masks the folder's ACL); the runner (not root) reads the relay's `host.json` and
   `exit.json`; and a line the runner writes to the turn's `in.sock` reaches the CLI's stdin (an ACP turn).
   Those last two are read AS THE RUNNER on purpose: root reads anything, and a 0600 `host.json` once had
   the self check pass while every real turn waited out its start and ran as the runner.
3. A FAIL is a finding about this box (systemd, mounts, ACLs, iptables): fix it or stop here. Do not name an
   agent while any line fails.

## Stage 3: one agent

1. Pick a low-stakes agent whose turns you can see (a personal one, or hal). Set
   `RUNNER_TURN_USERS_AGENTS=<slug>`, restart `canopy-runners.service` and, once idle, the runners.
2. Give it a turn that reads its repo, runs git, uses a plugin skill and the canopy CLI, and has it print
   `id -un`: it must be `ct-<runner>-<slug>`, not the runner's user. It must also see the `canopy:` skills and
   canopy-web tools, and a command a canopy rail denies must be refused by the HOOK, not only by the OS. (The turn's events say `"relayed": true`;
   a turn whose turn-user relay never started is cleared and relayed as the runner, and logs
   `its turn user's relay did not start`.) Root's minute job also stops any turn-user attempt the runner no
   longer tracks. While it runs:
   `ps -o user,etime,comm -u ct-<runner>-<slug>` shows its CLI, and
   `ls -l ~<runner-user>/agents/<slug>` is a link into `/var/lib/canopy-turns/`.
3. Check what the person sees: the session's transcript on canopy-web, a follow-up message in the same
   session (resume), and the turn's result. Then a turn with a runner handoff in the middle of it (adoption
   by the next daemon): change one of the runner's features from canopy-web while the turn runs.
4. Watch for refusals: the runner's `turn_users` check on canopy-web goes amber with how many recent turns ran
   as the runner instead, and why the last one did (every one is in
   `journalctl -u 'canopy-runner@*' | grep "not as its agent's own user"`). A chat's turn, a scheduled or
   dispatched one and one an email started must all run as the agent's user. Each refusal names
   why; a refusal is a turn that ran as before, not a failure, but a steady stream means the box or the agent
   needs something the mirror does not give it yet.
5. A day of that agent's turns with no new failure before the next step.

**Back out:** empty `RUNNER_TURN_USERS_AGENTS` (or remove `RUNNER_TURN_USERS`) and restart. The adopted folders
keep working through their links; to put them back where they were:
`turn_broker.py --release <runner-id> <slug>`.

## Stage 4: widen

Add agents a few at a time, then `RUNNER_TURN_USERS_AGENTS=` empty for all of them, then the next box, re-running
the self check on each box first. Only after a box has run every agent this way for a week do its runners'
own copies of the toolchain (`~/.local/lib/node_modules`, `~/.cache/ms-playwright`, `~/canopy-web`) become
safe to remove.

## Known limits

- A confined, sensitive-data or runner-login-folder turn (`CLAUDE_CONFIG_DIR` in the runner's home) always
  runs as the runner.
- A runner's own Playwright browsers are not replaced: a turn's `playwright install` of a new version must
  still work, and the shared folder is read-only.
- A turn user has no `~/.config/gogcli` (the box's shared gog client): an agent whose gog needs it there will
  show it in Stage 3.
- It keeps agents from reading each other's folders and the runner's secrets; it is not a wall against an
  agent set on breaking out. The runner still runs `git` (status, fetch, worktree) in clones the agent's turn
  can write, and a repo's own config can name commands for git to run.
