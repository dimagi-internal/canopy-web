# How a cloud runner updates itself

**Ship a runner change by merging it and deploying canopy-web.** Within 30 minutes each box installs it. Operating a
box is `runner/ec2/README.md`; the laptop runner follows the same rule
([runner-credentials.md](runner-credentials.md)).

`canopy-runner-update.timer` runs `runner/ec2/update_runner.sh` (as root on a box of several runners, as the service
user on a box of one). It asks canopy-web for **its own row's `expected_code_sha`**: the newest commit touching any
path in `SHA_PATHS` in the DEPLOYED image, so already through CI, the merge queue and a deploy. It compares that with
`/opt/canopy-runner/build-info.json`, the stamp of whoever installed the running bytes. If they differ it installs that
commit's files, re-stamps, and hands off (next section), or restarts an idle runner.

- **Only a commit on canopy-web's `main` is installed** (`trusted_commit`, which fetches `refs/heads/main` itself). Any
  other sha is refused, the running code stays, and the runner's `update` check says so. The runner's package clone
  (`sync_runner_src`) and the brokers follow the same rule.
- **It never tracks `origin/main`.** That would run code nothing has deployed, and leave the box reading as stale for
  good.
- **`SHA_PATHS` is the list of what makes a box update.** A file a box runs that is missing from it never ships alone.
  `runner/ec2/tests/test_update_runner_sh.py` pins the copies equal.
- **A stale busy marker is not "busy".** The daemon rewrites `in-flight` every heartbeat; one older than 120 s means it
  stopped, wedged or is crash-looping, which is what an update may fix.
- **It only ever GETs.** A heartbeat from the updater would show a dead daemon as online.
- **It is its own systemd unit**, because a runner that crash-loops could never update itself.

Watch it: `journalctl -u canopy-runner-update -f`. Every tick ends in one `decision: <verdict> — <detail>` line, also
written to `/opt/canopy-runner/update-last.json`, which the daemon reports as the `update` health check. On the box, as
the user the timer runs as:

```bash
canopy-runner-update --check          # current|stale|busy|unknown; changes nothing
canopy-runner-update --ref my-branch  # run a branch, deliberately (not checked against main)
canopy-runner-update --from-secret    # go back to the published seed
```

**The first-boot seed** (Secrets Manager) is installed only when there is no `cloud_runner.py` on disk: fetching it at
every start would undo every update. `up.sh` refuses to publish one whose sha it cannot resolve or whose files have
uncommitted changes (`--allow-dirty` overrides): a box with no stamp answers `unknown` for good, which looks like a box
that is up to date.

## Turns survive an update (handoff and adoption)
An update neither waits for an idle box nor costs the turns running on it.

- **The unit's main process is a supervisor** (`cloud_runner.py` with no argument →
  `supervise_main`). It runs the daemon as its child (`cloud_runner.py --daemon`) and
  never restarts on an update. **Each turn's agent CLI runs under a relay**
  (`cloud_runner.py --turn-host <dir>`, its own session, in the unit's cgroup): the
  relay owns the CLI's stdio — stdout to `wire.log`, stdin from a 0600 unix socket,
  stderr to `stderr.log` — and writes the exit status to `exit.json`. The CLI never
  talks to the daemon's pipes, so the daemon can go away under it.
- **Per-turn state** lives in `<state dir>/turns/<turn id>/` (0700; the state dir is
  beside the in-flight marker: `/opt/canopy-runner` on a box of one runner,
  `~cu-<id>/.canopy-runner` on a box of several): `turn.json` (the claimed turn minus
  any credential, phase, cwd, agent, CLI session, which attempt is current) and one
  `attempt-<n>/` per CLI process (`spawn.json` argv/cwd, `host.json` relay and CLI
  pids, `wire.log`, `progress.json` — how far the stream was emitted and shipped —
  and `exit.json`). The turn's environment (its secrets) is inherited, never written.
- **Handoff:** the updater installs, then `kill -HUP <supervisor pid>`
  (`supervisor.json`). The supervisor sends the daemon SIGUSR1: it stops claiming and
  exits without waiting on its turns (a finish already being posted gets 20s). The
  supervisor starts the new bytes at once.
- **Adoption:** the new daemon's first act after pairing (`adopt_turns`, before any
  sweep and before the bootstrap) is to take over every turn left in the state dir:
  a live relay, or a CLI that exited while no daemon was there, is ADOPTED — its
  lease rides this daemon's heartbeats again, its stream is re-read from the start
  for its state but nothing already emitted or shipped is sent twice, and its finish
  is reported exactly as the old daemon would have (`claude -p` and ACP alike: an
  ACP adapter's `session/prompt` reply is awaited on the replayed log, and an agent
  request the old daemon already answered is not answered again). A turn whose
  process is gone with no exit status is reported **failed** with that reason (and its
  session, so it is never re-run blind); one cut off during its setup is reported
  failed without a session (canopy-web runs it again). The start sweeps
  (`sweep_turn_envs`, agent worktrees) skip adopted turns. One journal line says what
  was adopted, reported and swept.
- **Pinned turns still wait.** A caller's confined turn and every turn on a
  sensitive-data box are not adopted (their environment is built for one process and
  is never written down), nor is a plain job (`cloud_runner.adoptable_turn`); the in-flight marker counts them as `pinned`, and the
  updater defers while any is in flight, saying so in its decision.
- **What still stops turns:** a stop of the UNIT — the box shutting down,
  `systemctl stop|restart`, the idle restart — signals the supervisor SIGTERM; it
  passes it on, the daemon drains for `STOP_DRAIN_SECONDS` and systemd's
  cgroup kill ends the relays. A daemon that crashes is restarted by the supervisor in
  10 s with its turns adopted; five exits in five minutes and the supervisor exits,
  leaving it to systemd. A daemon that exits 0 stops the unit.
- **Opt back into idle-only:** `touch /opt/canopy-runner/update-idle-only` (or
  `UPDATE_IDLE_ONLY=1` in the updater's environment). `RUNNER_ADOPT_TURNS=0` in a
  runner's environment runs turns as the daemon's children again (every turn pinned);
  `RUNNER_SUPERVISOR=0` runs the daemon as the unit's main process (no handoff at all).
- **Every turn transition is one structured line** in the journal
  (`turn-lifecycle {"turn": …, "event": claimed|started|adopted|lease_renew_failed|
  lease_renewed|exited|reported|lost|swept|handed_off|left_for_requeue, …}`) and,
  except `swept`/`handed_off`, a `lifecycle` event on the turn itself. A turn whose
  lease lapses anyway is closed LOST with a note naming the runner, its last
  heartbeat and whether it was still beating (`claim.lease_lapse_note`).

## The Claude Code a turn runs on

Every ACP turn runs on the machine's own `claude`, never on the one the ACP adapter bundles (an adapter
pins an Agent SDK that pins a Claude Code, so its bundled CLI is as old as the adapter pin).
`canopy_acp.AcpAgent` sets `CLAUDE_CODE_EXECUTABLE` to it when it is at `CLAUDE_MIN_VERSION` or newer
(`runner/packaging/versions.json` `claude_code.min_version`); below that, the turn falls back to the bundled
CLI and the runner's `claude_cli` health check fails with the reason. A cloud box keeps its `claude` current on
every runner start (bootstrap's `ensure_claude_current`, or `shared_env.py` on a shared toolchain), 48 hours
behind Claude Code's releases and only onto one that passes a start check; a laptop's updates itself. Versions, bumps and rollback: `docs/runbooks/upgrading-the-runner-stack.md`.

## Claude artifacts in every turn

Claude Code leaves its `claude-artifacts` MCP server (Slides, Design System, Docs and the other artifact
types, made with its create_from_type tool) out of every Agent SDK session. Canopy always turns it on: every
full turn, on a cloud box or a laptop runner, gets `CLAUDE_CODE_ARTIFACT=1` with `CLAUDE_CODE_EXECUTABLE`
set to the machine's own `claude` (`canopy_acp.AcpAgent`, and `cloud_runner._artifact_env` for a cloud box),
when that `claude` meets the minimum. There is no per-agent or per-box switch. In a cloud chat, every
permission prompt about an artifact is answered yes without asking the person (`blocked-agent-menus.md`).

A confined (caller's) turn gets Claude Code's own off switch, `CLAUDE_CODE_DISABLE_ARTIFACT=1`
(`cloud_runner.CONFINED_ARTIFACT_ENV`): the artifacts tools act as the claude.ai account behind the runner's
Claude credential, which every agent on the runner shares, so a caller could list and read that account's
private artifacts, and whatever their turn made would be private to it, a link they could not open.

The runner's setup-token is enough, but what it makes belongs to the claude.ai account that minted that
token: private to it. A runner with several tokens in its cascade switches account as it moves down the
list. To make one in a person's own account, or to see a Design System shared with them, the turn has to
run on that person's claude.ai login.
