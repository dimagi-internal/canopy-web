# canopy_runner

A laptop-side runner (stdlib-only) that watches for claimed turns on the
canopy-web harness and routes each one to a **visible emdash session**, driving
emdash's real UI over the Chrome DevTools Protocol (create a new session, or
reuse the existing session for that thread). It never writes to emdash's DB —
the only emdash-DB access is READ-ONLY (`emdash.py`: `task_state`,
`list_open_sessions`, `list_recently_archived_tasks`), because the DOM can't
answer "does this session still exist?" — emdash virtualizes the sidebar, so a
scrolled-out task is invisible to it. A MISSING db is a legitimate "no emdash
here" and every read still degrades gracefully to it (`"unknown"`/`[]`). A real
READ FAILURE (locked/corrupt db, or a renamed column the SQL names) is
different: `task_state` still degrades to `"unknown"` (a false "gone" there
would duplicate a live session), but `list_open_sessions` and
`list_recently_archived_tasks` now raise `EmdashReadError`, and the runner
skips that session report rather than POSTing an empty list that would clear
every binding server-side. `verify-emdash` (below) remains the proactive check
for the schema drift that causes such a failure.

## Session runtime: emdash, Claude desktop or Claude CLI

A runner opens new sessions in **emdash** (the default), in the **Claude
desktop app's Code tab**, or runs them itself, headless (**Claude CLI**). Flip it any
time:

- **canopy-web:** Supervisor → the runner → **Session runtime** → *emdash* /
  *Claude desktop* / *Claude CLI*. Available to the runner's owner and its admins.
- **On the box:** `canopy-runner runtime set claude-desktop|claude-cli|emdash`
  (`canopy-runner runtime` shows the current setting). This sets the same switch
  on canopy-web; `set claude-cli` also installs the ACP adapter if it is missing.

Nothing needs restarting. The runner reads the setting off its next heartbeat,
so the flip takes effect within seconds. It's safe while sessions are live,
because it only decides where **new** threads open. A thread already running in
emdash keeps going in its emdash session, and a thread already running in Claude
desktop keeps going there, including follow-ups. Routing, projects and pairing
are identical either way. A caller's confined turn always runs on emdash, where
confinement is enforced.

How a Claude desktop session is driven (`desktop.py`):
- **New thread:** the runner makes a `git worktree add` from the same checkout emdash
  uses for that project, writes the worktree's `.claude/settings.local.json`
  (the `canopy-desktop` mod plus a tool allow-list), seeds a `claude -p` session,
  and imports it into the app with `claude://resume?session=<id>`.
- **Submitting:** the mod (`desktop_mod/`) runs inside the app's session and submits
  the prompt as the person's words. `/agent:turn` goes through `$.command.run`.
- **Reporting:** the runner tails the session's transcript into canopy-web, and a
  permission card waiting in the app is reported as `needs_input`.
- **Waking:** a follow-up into a stopped session wakes it with the same deep link.
- **Focus:** that deep link brings Claude.app to the front of *its* macOS session
  once per new session (not for follow-ups). That's invisible on a
  fast-user-switched runner account, and noticeable on the account you're typing
  in: Claude comes to the front for about a quarter second, then the runner
  gives focus back to the app that had it. Starting sessions through the app's
  `start_session` tool (no link, no focus) is off because the app refuses starts
  that no person typed (`CANOPY_DESKTOP_START_SESSION=1` turns the attempt on).
- **Keep the app running:** Claude.app must stay running (it may be hidden), and
  the runner starts it if it isn't. Quitting it stops that runtime's sessions.
- **Windows:** the deep link goes to the claude:// protocol handler the app
  registers (`os.startfile`), which also starts the app when it isn't running; there
  is no focus hand-back, and a stop cannot end the turn's shells (no `ps`). The CLI
  the app bundles is found under `%APPDATA%\Claude\claude-code`. Not yet run on a
  real Windows box. Claude CLI is the better fit on a Windows box someone
  is typing on: it never takes the focus and stops over ACP.

How a Claude CLI session is driven (`desktop.py` + `headless.py`):
- **Never the app, never a deep link, so nothing takes the focus.** A new thread
  gets the same worktree, settings and mod as a Claude desktop session, and the
  runner runs the turn over ACP — the cloud runner's executor (`runner/canopy_acp`),
  with `@agentclientprotocol/claude-agent-acp` installed under `~/.canopy/acp`.
  You watch and steer it in canopy-web; an agent turn runs to completion there.
- **Opening it in the app is your click:** canopy-web's IDE → right-click the
  session → **Open in Claude desktop** opens exactly that session
  (`claude://resume?session=<id>`), once its turn has ended. Not the app's own
  "Import N Claude Code CLI sessions" card, which imports every session on the box.
- **One live process per session.** Two Claude processes on one session fork it
  silently, so a headless turn's process lives for that turn only. Once the app
  holds the session (the mod stamps `alive`), follow-ups go in through the mod;
  when the app's process is gone, they run headless again.
- **The mod stays out of headless turns:** they run with `CANOPY_HEADLESS=1`.
- **No emdash needed** (Windows, or a laptop without it): a `claude-cli` box
  claims and reports ready with emdash closed or absent. It drives the projects
  emdash holds whose checkout is on this box, if any, plus its own list in runner.json's `project_paths`.
  A person fills that list from the runner's Settings on canopy-web ("Agents on this computer": use a
  folder already there, or download it); `canopy-runner projects add <name> <checkout>` (`list`,
  `remove <name>`) does the same from a terminal. The running daemon reports the change on its next tick. A follow-up on a thread
  still held by an emdash session needs emdash, and fails while it is closed.

## Adding a repo from canopy-web

An agent runs on this laptop only once emdash holds a project named after it.
Nobody has to make that project by hand at this Mac: a person asks on canopy-web
("Get it there…" → *Add it there now* where a laptop lacks an agent's repo, the
runner page's Routing → Repos, or *Add repo* on `/ide`), and the ask arrives on the
heartbeat reply as `add_projects`. `add_project.py` then:

1. reports it added if emdash's DB already has a project by that name;
2. `git clone`s the repo into `~/emdash/repositories/<name>` (else
   `~/emdash-projects/<name>`) in the background, with this account's own git
   credentials and no prompt (a private repo this account cannot read fails with
   git's words); a folder already there is used only if its `origin` is the same repo;
3. opens it in emdash's **Add Project → Pick Directory** dialog over CDP
   (`cdp/emdash_control.mjs add-project`), named exactly as asked — waiting while a
   person has a dialog open;
4. checks emdash's DB holds the project, and reports the outcome to canopy-web.

It never writes emdash's DB, and a failure marks only that ask failed — never this
runner not-ready. A `claude-cli` runner clones the same way and then, instead of
steps 3 and 4, records the checkout in runner.json's `project_paths` (above).

## Layout

`main.py` is the LOOP and the CLI. Every subsystem it drives owns its own module,
so "where does X live" has exactly one answer:

| module | owns |
|---|---|
| `main.py` | the poll loop, claim→execute, pause, and the argparse CLI |
| `config.py` / `client.py` | the config file; the control-plane HTTP client |
| `execute.py` | routing one claimed turn into an emdash session |
| `sessions.py` | reporting the open emdash sessions this box can see |
| `chat_pump.py` | driving a chat turn to completion across ticks |
| `streams.py` | live transcript push while a viewer is attached |
| `hooks.py` | hook tool-events, and answering a blocked agent's dialog |
| `menu.py` | parsing a dialog off the rendered screen (pure) |
| `cdp_control.py` + `cdp/` | driving emdash over CDP (Python wrapper + Node sidecar) |
| `emdash.py` | the two READ-ONLY emdash DB queries |
| `add_project.py` | adding a repo canopy-web asked for: clone it, add it in emdash's UI, verify, report |
| `transcript.py` / `tail.py` | resolving and incrementally reading transcripts |
| `inbox.py` | the email turn producer (canopy-web fires schedules itself) |
| `provenance.py` / `update.py` / `_build_info.py` | what code this box runs, and whether to update |
| `desktop.py` / `headless.py` | the Claude desktop and Claude CLI session runtimes; the headless ACP executor |
| `cancel.py` / `failure_log.py` | the shared "stop this turn" set; repeat-aware retry logging |
| `readiness.py` / `wake.py` / `dialog.py` | can-I-fire; the WS wake channel; the native prompt |
| `pair.py` | one-time setup of a new account: pair, ports, runner.json, launcher |

Two rules keep this honest. **Dependencies point one way** — `main` imports its
subsystems, never the reverse; `cancel.py` and `failure_log.py` are leaves precisely
so `chat_pump` and `streams` can use them without importing their caller. And
**menu PARSING stays in `menu.py` while menu ANSWERING lives in `hooks.py`**, because
answering resolves a cwd/session_key to an emdash task — hook-shaped, and putting
them together would make the two modules import each other.

## One-time laptop setup

A runner is per **macOS account** — the fleet runs one for each account on a laptop
(Claude-subscription failover), each with its own emdash on its own debug port. Adding
one is a single command, run as that account.

**Prerequisites** (once per account): `uv`; a canopy-web checkout at
`~/emdash-projects/canopy-web` (or set `CANOPY_WEB_REPO`), pulled to current `main`;
a canopy-web PAT at `~/.claude/canopy/workbench-token` (the `canopy:canopy-web-pat-mint`
skill writes it); Xcode CLT for the menu-bar app (`xcode-select --install`, optional).

```bash
runner/canopy_runner/scripts/install-runner.sh --workspace dimagi
```

With no `~/.canopy/runner.json`, the installer first runs **`canopy-runner pair`**, which:

- **pairs** with canopy-web — `POST /api/harness/runners/` as the PAT's user. The name
  defaults to `<macos-user>-mbp-cdp` (the account comes from the uid, never
  `$LOGNAME`); the agents default to the union of what your *other* runners serve
  (it reports its `projects` itself, later). `--workspace` is needed only if you belong
  to several workspaces — it refuses to guess and lists them. A runner's workspace
  gates who can SEE it; what it may work for follows `owner`.
- **picks free ports**: the first `cdp_port` from 9222 and `hook_port` from 8787 that no
  sibling account's `/Users/*/.canopy/runner.json` claims and nothing is listening on.
- **writes `~/.canopy/runner.json`** (below), mode **0644** on purpose: the next
  account's port scan reads it, and it holds no secret — `token` is a `@path`
  reference, and the PAT file itself stays private.
- **builds `~/Applications/Emdash CDP.app`** (Spotlight: "Emdash CDP") — a launcher that
  quits emdash and reopens it with `--remote-debugging-port=<cdp_port>`.

…then carries on into the normal install (step 4 below: daemon, updater, menu-bar app).

It is **idempotent**. If `runner.json` exists it never pairs again: `--pair` on a
paired box only confirms the runner still exists server-side (and keeps the launcher in
step with `cdp_port`); a config naming a runner the server no longer lists (retired, or
someone else's) is an error, never a silent second runner. A name clash with an existing
runner is refused too — adopt it with `--runner-id <id>` or pick `--name`. Overrides:
`--name`, `--agents a,b`, `--base-url`, `--runner-id`, `--no-pair`; preview with
`canopy-runner pair --dry-run --workspace dimagi`.

**The one manual step:** relaunch emdash via **Emdash CDP** so it listens on this
account's port. The installer says so when the port is not answering. The launcher
**quits emdash first, which kills every session running inside it** — pick your moment.

### Doing it by hand

What `pair` automates, for reference or a non-macOS box:

1. **Launch emdash with its debug port** (`--remote-debugging-port=<cdp_port>`). The CDP
   sidecar's node deps are provisioned by the installer and re-checked at every daemon
   start — there is no separate `npm install` step.

2. **Pair the runner** with canopy-web (`GET /api/workspaces/` lists your slugs;
   `workspace` is required if you have more than one — the server 422s without it):
   ```bash
   curl -X POST {base}/api/harness/runners/ \
     -H "Authorization: Bearer $(cat ~/.claude/canopy/workbench-token)" \
     -H 'Content-Type: application/json' \
     -d '{"name":"jj-mbp-cdp","kind":"emdash","workspace":"dimagi","capabilities":{"agents":["echo"]}}'
   ```
   — note the returned `id`.

3. **Write `~/.canopy/runner.json`** (see `canopy_runner/config.py` for the
   full field list):
   ```json
   {
     "base_url": "https://canopy.dimagi.com",
     "token": "@~/.claude/canopy/workbench-token",
     "runner_id": "<uuid from step 2>",
     "emdash_db": "/Users/<you>/Library/Application Support/emdash/emdash4.db",
     "cdp_port": 9222,
     "hook_port": 8787,
     "poll_seconds": 5,
     "inbox_poll_seconds": 300,
     "mailboxes": {},
     "forward_sessions": true
   }
   ```
   `token` may be a literal value or `@/path/to/token/file` (read + stripped
   at load time). Unknown/legacy keys in the file are ignored, not rejected.
   The emdash data directory is `emdash` on newer installs and `Emdash` on older
   ones — use whichever `ls ~/Library/Application\ Support` shows.

   **Email trigger.** Which mailboxes this box reads is DISCOVERED — there is
   nothing to configure. At startup and every `mailbox_probe_seconds` (600) the
   runner takes every mailbox canopy-web serves it (`GET
   /api/inbound/runner-mailboxes`), finds the gog clients holding a token for each
   (`gog auth tokens list`, no network), and keeps the ones where a one-message
   `gog gmail search` succeeds. The log says one line per mailbox ("readable via
   client X" / "no token" / "token but search failed: …"), the readable list
   rides the heartbeat, and the push doorbell rings only runners that can read the
   mailbox (the Inbound push page shows who can). It polls those every
   `inbox_poll_seconds` and enqueues an email-origin turn per new thread — the
   runner then reuses that thread's existing emdash session (continuity) or spawns
   a fresh one, rehydrating context. Cross-account: the durable link lives in
   canopy-web, so switching macOS accounts continues the thread (fresh local
   session, rehydrated) rather than losing it.

   `mailboxes` is an optional per-agent OVERRIDE, `{}` by default: a non-empty
   entry such as `{"hal": {"account": "hal@dimagi-ai.com", "client": "canopy",
   "query": "in:inbox is:unread from:@dimagi.com"}}` replaces what was discovered
   for that agent (pin a client, narrow the search).

4. **Install the daemon.** One command — it also renders and loads the launchd
   job, and provisions the sidecar's node deps:
   ```bash
   runner/canopy_runner/scripts/install-runner.sh
   ```
   This is also the **update** command: re-run it after any runner change. It
   installs a SNAPSHOT of `origin/main` into its own tool venv, so the daemon's
   code cannot be moved by a `git checkout` in your working tree.
   Pass `--ref <branch>` to install something else deliberately, or
   `--no-launchd` to install without touching the running daemon.

   It restarts the daemon, so avoid running it mid-turn.

   It also installs a second launchd job, `com.canopy.runner.updater`, which
   **auto-updates this box** every 30 minutes (`--no-auto-update` to skip).
   What it does and does not do:

   - It tracks the **deployed** runner sha (`expected_code_sha` off this
     runner's own row), never `origin/main` — so it only ever installs code
     that has been through CI, the merge queue and a deploy. A merged runner
     change reaches the fleet when canopy-web is deployed, not at merge.
   - It **never restarts mid-turn**: the daemon publishes an in-flight count
     each tick and the updater defers while anything is in flight. On a box that
     always has something in flight, the daemon stops taking new turns after half an
     hour of that, for long enough to let the running ones end (15 minutes at most),
     then updates. A turn that outlasts it keeps running, and the box claims again and
     retries an hour later (`update.ClaimHold`).
   - It is a **separate** job on purpose. A runner that updated itself could
     ship a version that crash-loops on startup and then never update again —
     it would never heartbeat, never learn it was behind, and stay bricked.
     An independent timer keeps checking whatever state the *runner process* is
     in, so shipping a fix is enough to rescue every box that is still running.
   - **It does not survive the macOS account logging out.** Both jobs are
     LaunchAgents in one login session, so the independence above is
     independence *from the runner*, not from the machine: a logout stops the
     runner and its rescuer at the same instant, and nothing on that box
     updates, self-heals, or reports until somebody logs back in. Auto-update
     covers "the runner is broken"; it cannot cover "nobody is home."
     A logged-out box shows as dark on its runner page; liveness is a fact
     there, not an alert (`docs/architecture/alerts.md`, the raise bar).
   - Testing a branch on a box? The updater will revert it to the deployed sha
     within 30 minutes. `launchctl bootout gui/$(id -u)/com.canopy.runner.updater`
     first, or install with `--no-auto-update`.

   **On Windows, run `scripts/install-runner.ps1` instead** — same steps, Task
   Scheduler in place of launchd. See "Windows" below.

   The timer runs `~/.canopy/canopy-runner-update` (a copy of this script placed
   there by the install) rather than the script in your checkout — macOS names
   background items after the executable, so pointing at the repo made canopy's
   updater show up in System Settings › Login Items as `install-runner.sh` from
   an "unidentified developer".

   Its log is `~/.canopy/updater.log`. Ask any box what it thinks with
   `canopy-runner update-check --config ~/.canopy/runner.json`, which prints
   `current|stale|busy|unknown <expected-sha>` and never writes anything.

   The `realtime` extra (the WebSocket wake listener — instant claims instead of
   up to a 5s poll delay) is installed as part of this, into the tool venv's own
   interpreter; never `pip install --user` it against the PATH `python3`, which a
   `brew upgrade python` silently drops back to poll-only. The log should read
   `wake listener connected: wss://…`.

5. **Sanity-check / smoke test** the config:
   ```bash
   canopy-runner --version                                   # what this box is on
   canopy-runner run --config ~/.canopy/runner.json --once
   ```
   → should report `idle` (no claimed turns yet), or `cdp_down` if emdash isn't
   up on its debug port.

## Commands

- `run` (default when no subcommand is given) — the main watch loop. `--once`
  runs a single iteration (used by cron/tests/launchd health checks);
  `--drain-one` claims + runs exactly one queued turn, then exits.
- `pair` — one-time setup of this macOS account (see "One-time laptop setup");
  idempotent, `--dry-run` to preview.
- `verify-emdash` — read-only check that canopy's emdash assumptions still hold
  — DB columns, worktree layout, DOM contracts, version (run after an emdash
  update; see below).

## What it tells canopy about its own errors

When the runner's own code fails, it tells canopy the kind of error, where in this code it happened, how often, and which
build it is (`error_report.py`, over the SDK's `canopy_sdk.errors`). It never sends what the error said, a message, a file's
contents, a path on this machine, or which machine it is, and it sends nothing while nothing fails. Set
`"report_errors": false` in `~/.canopy/runner.json` to send none.

## E2E check

```bash
TOKEN=$(cat ~/.claude/canopy/workbench-token)
```

1. Enqueue a turn:
   ```bash
   curl -X POST {base}/api/harness/turns/ \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"agent_slug":"echo","origin":"api","idempotency_key":"e2e-'$(date +%s)'"}'
   ```
2. Within seconds: an emdash session appears live in the sidebar (created or
   reused) running `/canopy:drain-turn echo`.
3. Poll the turn until it resolves:
   ```bash
   curl {base}/api/harness/turns/{id} -H "Authorization: Bearer $TOKEN"
   ```
   → `done`.
4. Close the laptop (or quit emdash), enqueue another turn → it stays `queued`
   (the runner reports `cdp_down` and doesn't claim); reopen → it executes.

## After an emdash update

emdash auto-updates. The runner drives emdash over CDP and reads its sqlite DB.
A MISSING db is a legitimate "no emdash here" and every read degrades
gracefully to it (`"unknown"`/`[]`). But only `task_state` stays fail-soft on a
genuine READ FAILURE too (any sqlite error degrades to `"unknown"`, because a
false "gone" there would duplicate a live session) — `list_open_sessions` and
`list_recently_archived_tasks` now raise `EmdashReadError` on a real failure,
and the runner skips that session report rather than POSTing an empty list
that would clear every binding server-side. Either way, a *silent* schema
drift — emdash renaming a column one of these reads names — is the thing to
worry about: it surfaces either as a `task_state` false-"unknown" (duplicate
sessions) or a skipped session report (the phone's list goes stale), with
nothing else in the log.

`verify-emdash` is the proactive guard. Run it after every emdash update:

```bash
python3 -m canopy_runner.main verify-emdash --config ~/.canopy/runner.json
```

It checks **four** surfaces, because canopy couples to emdash across four and
they fail differently:

| surface | what breaks | how it fails |
|---|---|---|
| `db schema` | the columns the sqlite reads name | silently — the reads are fail-soft |
| `transcripts` | the worktree-path convention | silently — a miss returns `None` and every caller `continue`s |
| `cdp dom` | the aria-labels + xterm selectors | loudly, but not until the next real turn |
| `version` | nothing — it is the reason to look | n/a |

Every check is **read-only**: it clicks nothing, opens nothing, selects no tab
and writes no row, so it is safe to run mid-turn on a working box.

- everything intact → exit 0. The version is stamped in
  `~/.canopy/emdash-verified.json`, so a later run can say "unchanged since the
  last clean check" and a version bump announces itself.
- something drifted → exit 1, naming it. A schema drift names each missing
  `table.column` (reconcile the SQL in `canopy_runner/emdash.py`, then
  `READ_SCHEMA`). A transcript drift names each session emdash can resolve and
  we cannot (teach the layout to `_worktree_bases` / `parse_emdash_worktree` in
  `canopy_transcript/paths.py`). A DOM drift names the contract (reconcile the
  selectors in `cdp/emdash_control.mjs`).
- the DB itself can't be read → exit 2 (bad `emdash_db` path, or emdash not
  installed). Distinct from 1 on purpose: "I could not look" is triaged
  differently from "I looked and it drifted".

Sections skip rather than fail when they cannot draw a conclusion — emdash not
running skips the DOM probe, an emdash older than 1.2 skips the transcript
check (it predates `provider_session_id`, the ground truth that check compares
against). A check that goes red on a healthy box is a check that gets muted.

### What emdash 1.2 changed

Kept here as the worked example, because it is the release that showed one
check was not enough. 1.2 moved **three** things at once:

- dropped `conversations.last_interacted_at` (its own migration train copied
  the values to `last_session_activity_at` first — that successor is emdash's
  choice, not our guess). The schema check named it immediately.
- changed the **worktree layout** from `worktrees/<repo>/emdash/<task>-<suffix>`
  to `worktrees/<repo>-<8 hex>/emdash-<task>-<suffix>`. Nothing was watching
  this, and nothing would have: sessions on the new layout resolved to no
  transcript, so they streamed nothing and backfilled nothing, indefinitely,
  with no error anywhere. This is why the `transcripts` check now exists.
- added `deleted_at` to `tasks`/`projects`, and asks for live tasks as
  `and(isNull(archivedAt), isNull(deletedAt))`. Canopy's reads now match that,
  so a soft-deleted task stops being reported as an open session.

## Windows

The runner is **not** macOS-only, and never mostly was. Everything it does is
portable — `inbox.py` shells out to `gog` and does date math,
`cdp_control` drives emdash through `node`, `transcript`/`tail` are pure
pathlib, and emdash itself ships `emdash-x64.exe` / `.msi`. What was macOS-only
was the **supervision**: two launchd jobs, and one inline `launchctl kickstart`.

That split now has exactly two homes:

| | macOS | Windows |
|---|---|---|
| installer | `scripts/install-runner.sh` | `scripts/install-runner.ps1` |
| supervisor | launchd | Task Scheduler |
| runner job | `com.canopy.runner` | `\Canopy\canopy-runner` |
| updater job | `com.canopy.runner.updater` | `\Canopy\canopy-runner-updater` |
| run-now verb | `launchctl kickstart gui/<uid>/<label>` | `schtasks /Run /TN <task>` |
| in-process split | `canopy_runner/platform_jobs.py` | same file, other branch |

Setup mirrors the macOS steps above:

```powershell
# 1. emdash with its debug port (the CDP equivalent of the "Emdash CDP" app):
#    make a shortcut to emdash.exe whose Target ends with
#    --remote-debugging-port=9222
# 2. pair the runner (same POST as above), then write %USERPROFILE%\.canopy\runner.json
#    — note the Windows emdash DB path:
#      "emdash_db": "C:\\Users\\<you>\\AppData\\Roaming\\Emdash\\emdash4.db"
# 3. install:
.\runner\canopy_runner\scripts\install-runner.ps1
```

`-NoTasks`, `-NoAutoUpdate`, `-Ref` and `-IfStale` mean what `--no-launchd`,
`--no-auto-update`, `--ref` and `--if-stale` mean for the bash installer.

Three Windows differences that are behaviour, not cosmetics:

- **Task Scheduler has no `StandardOutPath`.** launchd redirects a job's stdout
  for free; Task Scheduler does not. Both jobs are wrapped in
  `cmd.exe /c "... >> log 2>&1"` so `~\.canopy\runner.log` and `updater.log`
  exist exactly as on macOS. Without that wrapper the logs are empty — which
  looks identical to a healthy quiet runner.
- **`KeepAlive` becomes restart-on-failure**, plus `ExecutionTimeLimit 0`.
  Task Scheduler otherwise stops a task after three days by default, which
  would read as a runner that mysteriously goes dark midweek.
- **Same session boundary.** The tasks are registered for the interactive user,
  not as a Windows service, because the runner drives emdash's real UI over CDP
  and needs a desktop session. Logging out stops both jobs together — the same
  limit the updater plist documents, with the same countermeasure (the
  supervisor's dark-runner banner).

**What is verified, and what is not.** `platform_jobs` is unit-tested on both
branches from either host (`tests/test_platform_jobs.py`), and the installer is
parse- and PSScriptAnalyzer-clean. It has **not** been executed on a Windows
box — there is none in the fleet yet. Treat the first Windows install as a
bring-up: run it with `-NoTasks` first, confirm `canopy-runner update-check`
answers, then register the tasks.
