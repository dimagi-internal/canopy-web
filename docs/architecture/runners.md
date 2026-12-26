# Runners: how an agent runs, the tenant gate and what a box may hold

How an agent runs, which workspaces a runner serves, setting up a machine's runners,
opted-in projects, a runner leaving and which agents a box may hold. The rest of the runner story is split by
subject: [runner-routing.md](runner-routing.md) (the ordered runner lists and rules that pick the box,
the CLI, the claim, turn mode), [runner-flags-and-schedules.md](runner-flags-and-schedules.md)
(host-required runner flags, scheduled turns), [runner-credentials.md](runner-credentials.md) (the
identity and credentials a turn is handed, keyless sign-in, the runner software) and
[runner-fleets.md](runner-fleets.md) (fleets, account lists, readiness). Who may *edit* each of these is in
[`access.md`](access.md) (→ "Runner roles", "Turn mode"); the routes are in
[`api-runners.md`](api-runners.md), [`api-turns-and-routing.md`](api-turns-and-routing.md) and [`api-agents.md`](api-agents.md).

Start reading at `apps/harness/claim.py` (the claim), `apps/harness/claim_reach.py` (its read-only
explanations: `turn_reach`, `unclaimable_queued_turns`) and `apps/harness/routing.py` (every routing
predicate, re-exported from `routing_orders`, `routing_machine`, `routing_serving` and
`routing_projects`). The claim, turn status, the unclaimable report and the topology all ask those
same functions, so they cannot disagree.

## Two ways an agent runs

1. **Use it yourself in Claude Code, no runner.** `canopy agent use <slug>` installs the agent's
   plugin, enrols this computer's key so it can read the agent's secrets, and records the person's
   sessions as **direct turns**. Who may: `turn_context.resolve_turn_context` gives the whole agent
   to its owner, admins and anyone with an editor line (`apps/agents/credentials/licenses.py`).
   A computer without the runner app gets a `computer` runner made for it that only holds its device
   keys: it never claims or heartbeats and is left out of every fleet list, routing picker and health
   report. Detail: [`access-direct-use-and-admission.md`](access-direct-use-and-admission.md) → "Direct use of an agent".
   A stored agent's plugin is cloned from canopy's own repository of it instead of GitHub ([stored-agents.md](stored-agents.md)).
2. **Let it run on its own, on a runner.** A laptop running the runner app or a fleet cloud box.
   Schedules, mail and dispatches start these turns; schedules fire from canopy-web itself, so no
   laptop has to be awake.

An agent used only the first way is complete without a runner (`apps/agents/setup.py`, the `runner` step).

### Private runners

A **Private** runner (`Runner.private`, owner only) takes no fleet work, only what its owner pins or
binds to it, plus the owner's direct turns on that computer (`Runner.directed_only`). Those sessions prove
themselves with the box's device key, which may read an agent's secrets while its owner holds an
active licence. The computer is a `PrivateRunner` linked to the `Runner` (`PrivateRunner.runner`).

### Allowlisted agents, and directed-only by a person's word

- **Allowlist agents** (`Runner.only_agents`): non-empty, the box runs only those agents' turns and
  chats, however they reach it, a pin included. It never adds work; an agent still reaches the box
  only through its runner list or the order it follows. It is the person-set twin of a box declaring
  it runs one agent, and is asked in the same places (`routing.serves_refusal`,
  `turn_serves_refusal`, `runner_target_q`) so the claim, turn status, the unclaimable report, the
  vault and what the box prepares agree.
- **Directed only** (`Runner.directed`) is a runner admin's setting, never something the box declares;
  a private runner is always directed (`Runner.directed_only`). A test box (`up.sh --test`) pairs with it
  on. For a sensitive-data box, allowlist its agents and leave directed-only off: directed-only would
  leave their routed turns with no taker.
- A runner has one name, changeable in its Settings. For a cloud box that string is also its host: renaming
  moves `Runner.host` with it and carries the runner's session records along, and the box's own heartbeat does
  not put the old host back (a laptop's host stays the machine, `user@machine`). The box keeps the name it
  paired as (`Runner.paired_as`), and pair-by-role matches on either, so a replaced
  instance re-attaches to a renamed runner.

## Which workspaces a runner serves (the tenant gate)

`routing.runner_tenant_slugs(runner)` (`apps/harness/routing_orders.py`) is THE answer, and every
runner-scoped predicate calls it: the claim and the schedule list (`api._runner_schedule_qs`) both, so
"every schedule this runner may fire produces a turn it may claim" holds by construction
(`tests/test_claim_schedule_parity.py`). It is the intersection of:

- **the OWNER's workspaces where they hold `AGENT_WORK`**. `Runner.owner` is server-assigned at
  pairing. **Never `Runner.workspace`**: that FK records where the box lives; one box serves a fleet
  spanning workspaces, and scoping by it leaves other workspaces' turns QUEUED forever. A NULL owner
  fails closed (empty set).
- **the workspaces the box is ENROLLED in plus every workspace below them** (`RunnerEnrollment`,
  `routing.covered_slugs`). Pairing enrolls only the workspace paired into; joining a workspace
  enrolls nothing; leaving one drops the owner's boxes' enrollment there
  (`apps/harness/departure.py`). A separate root is never covered, so a family workspace's box stays
  off Dimagi's work though one person owns both (`tests/test_runner_enrollment.py`).

**A cloud runner serves one tree.** `runners.enroll_runner` refuses (422) a `kind=cloud` runner's
enrollment in a different root (`runners._other_tree`): a cloud runner has its own Unix user, keys and
logins, so a machine serving two trees runs two runners. A laptop may span trees (one desktop
user); `RunnerOut.roots` / `spans_trees` say so, listing only trees the caller belongs to.

`Runner.capabilities` (agents, projects) is a caller-supplied routing HINT: intersected with the tenant
gate for project and session turns, never a substitute for it. Agent turns route by `RunnerAssignment`
and `runner_may_hold_agent`, tenant-gated through `routing.agent_tenant_q` (no NULL-workspace leg:
always AND it with `agent__isnull=False`); repo turns through `Turn.workspace`, session turns through
`chat_session.workspace`.

## How an agent comes to be served by a runner

A runner runs an agent's work when every one of these holds; `routing.why_cannot_run(runner, agent)`
(`apps/harness/routing_serving.py`) names the first that does not, what changes it and who can, and the
agent's runner list (`GET /api/agents/{slug}/runners`, `cannot_run`), the routing writes and a pin refusal
all show that sentence:

1. **It serves the agent's workspace** (the tenant gate above): its owner is an editor or above there, and the
   runner is enrolled in that workspace or one above it. The runner's owner or one of its admins enrolls it
   (`POST /api/harness/runners/{id}/workspaces`); a laptop may be enrolled in several trees, a cloud runner in
   one. Where the runner was paired (`Runner.workspace`) plays no part, so a laptop paired in `dimagi` and
   enrolled in a family root goes in that root's agents' orders (`apps/agents/api_routing.py::_runners_for_routing`).
2. **Its owner may hold the agent** (below): the agent's owner, an owner of its workspace or one of its admins.
   The agent's owner or a workspace owner adds an admin (`PUT /api/agents/{slug}/admins/{user_id}`).
3. **Nothing it reports rules the agent out** (`routing.cannot_serve`): a dedicated runner or allowlist, a laptop
   without the agent's emdash project, a box that could not set the agent up.
4. **Work is routed to it**: its row in the agent's runner list or a rule, the workspace order the agent follows,
   or a pin. Writing the agent's list needs `agent.work` on the agent and administering every runner it adds
   ([runner-routing.md](runner-routing.md)).

The list a box declares about itself (`capabilities.agents`) is none of these: it routes nothing and refuses
nothing. A client that refuses a pin from it disagrees with the claim; ask the server instead
(`GET /api/agents/{slug}/pinnable-runners` lists every box the caller may pin an agent's chat to).

## Several runners on one machine

A cloud machine runs several runners, each serving a workspace tree or a single agent. The machine
declares what each serves in `capabilities.serves` (`Runner.serves()`; server-owned once set, a
capabilities write can neither replace nor clear it). Runners on one machine share `Runner.machine_id`,
the IAM role ARN the box proved: set by `runners.set_runner_machine` and by pairing by role, never from a
role the box merely names.

`routing.serves_refusal(runner, slug)` (part of `cannot_serve`; `turn_serves_refusal` for a whole turn)
refuses an agent's runner for any other agent, any repo turn and any agentless chat, and refuses any other
live runner on that `machine_id` for that agent. Both are restrictions a box declares on itself, so
neither a pin nor a session binding gets past it: a pinned or bound turn would otherwise hand the box the
agent's secrets through `device_keys.runner_serves_agent`. The same refusal is asked by `claim_next_turn`,
the coverage check (`claim_reach._refined_allows`), `unclaimable_queued_turns`, `runner_routes_agent`,
`agents_routed_to`, `inherited_orders` and the routing writes
(`apps/agents/api_routing.py::_runners_for_routing`, 422 with the reason).
`prime_machine_runners` loads the siblings once per claim and per report.
A runner's token reaches only itself and the agents it serves: `tests/test_runner_serves.py`,
`tests/test_runners_on_one_machine.py`.

### Setting up the runners on a machine (`Runners`)

The stack parameter `Runners` lists them (`cloud_runner.parse_runners`); `up.sh --runners` and
`runner/ec2/README.md` cover the operator side. What the code does not make obvious:

- **A runner cannot reach the instance role.** Root owns the units (`cloud_runner.py --install-runners`);
  an iptables rule rejects IMDS for every uid but root's. A runner signs in with a software key in its
  home (DPoP via `canopy vault runner-session`), never a PAT. Its ECDH key is a KMS key used only through
  `runner/ec2/kms_broker.py`, which maps the caller's `SO_PEERCRED` uid to that runner's key and nothing
  else. `box.env` holds the stack's parameters and no secret.
- **Pairing, once per machine.** One invitation lists every runner (`RunnerInvitation.runners`); one
  `pair-by-role` call with the instance-role proof makes one runner per entry in one transaction
  (`apps/harness/machine_pairing.py`). The creator must still have `agent.work` in every runner's
  workspace, or nothing is made.
- **Re-attach and adoption.** A runner already paired this way (its active key a runner software key, on
  this `machine_id`) re-attaches with the same role and name and no approval; its new key replaces the key
  row in place (`machine_pairing._rekey`), so runner id, bindings and zero-knowledge wraps are kept and
  tokens bought with the old key end. **Anything else needs the approved invitation that lists the
  runner**, above all adopting a box paired before it ran several runners: a role proof alone (which any
  process on a box without the IMDS rule can make) never re-keys a runner. A different ECDH key waits for a
  person and drops the stale wraps; a runner with no active key (revoked) is refused. Every re-key emits
  `runner.rekeyed` and notifies the runner's approvers.
- **Runner key slots are pinned** by `up.sh`, and runner keys are `DeletionPolicy: Retain`.
- **A fleet member is such a machine too** when its fleet serves several trees: the same users, broker,
  keys and one `pair-by-role`, but joined on AWS's word and each tree under its OWN approval by an
  admin of that tree's root workspace, not one invitation (`runner-fleets.md` § A fleet for several workspace trees).

### Secrets off disk

- **On by default only for a runner with its own Unix user** (`cloud_runner.py` near `OFF_DISK_MIN_CLI`;
  `RUNNER_SECRET_FILES=0|1` overrides) and only with a new enough canopy CLI. The `secrets` health check
  says which path a box is on and why.
- A turn's env is resolved in memory, written 0600 to the turn's own tmpfs path and handed over as
  `CANOPY_AGENT_ENV_FILE`; it is removed in the turn's `finally` and swept at start. A value with line
  breaks is in it too, and one that cannot be handed over is named ([vault.md](vault.md) § A value with
  line breaks). A turn whose env
  has a source but cannot be resolved is not run: it fails `[runner] could not resolve <slug>'s
  credentials`, canopy-web re-queues it, and the box stops claiming that agent for a growing interval
  (`CRED_BACKOFF_STEPS`, via the claim's `paused` list) so the re-queue is not spent at once.
- `canopy agent prepare --runner` writes no `.env` or key file (`CANOPY_TURN_ENV_ROOT`).
- **gog.** Each agent has its own `GOG_HOME` and keyring password derived from the runner secret
  (`cloud_runner.gog_env`, the same derivation as canopy's `gog_home`). The inbox poller, full turns and a
  confined turn's mail path get only that agent's variables, never another agent's.

### The AWS broker (`canopy-aws-broker`)

A runner's turn cannot reach the instance role (it reads the runner seed secrets). `runner/ec2/aws_broker.py`
(root, uid from `SO_PEERCRED`) assumes the read-only role for it and hands back an hour of keys in
`credential_process` shape; its module docstring is the spec. **Only a caller whose uid is
one agent gets one**, and the agent must be listed for the role in `aws_broker.ROLES`. On an agent's own runner
(`agent:<slug>`) the uid IS the agent. A tree runner is always refused itself, because its agents' turns may share its uid; with the turn broker
on, though, an agent's turns run as its own turn user (`ct-<runner>-<agent>`, made only by root), and the broker
treats that uid as the agent on that tree runner (`aws_broker.turn_caller`). **And a person must have
vouched for that runner for that agent**: the request carries the agent's device endorsements (`canopy aws
credentials` reads them from `GET /api/agents/{slug}/aws-credentials/vouches`), and the broker itself verifies
one signed by a key pinned in `aws_broker.VOUCHERS` over the agent's id (`AGENT_IDS`) and the thumbprint of
the runner's own KMS key, read from KMS, never from the request (`aws_broker.vouched`). For a turn user on a
tree runner, the person's fleet charter for that tree, signed over the same key, also counts
(`aws_broker.chartered`): the agents the role is for are already the reviewed list in `ROLES`. It is the vouch a person
makes when they give the agent's vault to the runner; canopy-web only relays it and cannot make one. The KMS key
outlives the instance (`ecdh-kms.cfn.yaml` retains it), so a replaced machine, or a fleet member using its
fleet's key, needs no new vouch; deleting a vouch in canopy-web does not stop the broker, so withdraw it by
taking the runner off the machine or giving it a new key. The AWS side agrees separately: the role's trust
names only the instance roles allowed (`RunnerRoleNamePattern`). So no long-lived key is on the box
or in canopy-web, and neither canopy-web nor another agent's runner can get the role this way.
**It never makes a session of a write role** (`labs-readwrite`, `labs-config`): those need the live grant a person approved
(`apps/agents/api_aws.py`, `apps/agents/aws_grants.py`). Each set of keys handed out is its own `agent.aws.issued` event, and those are never pruned. The canopy CLI asks `canopy aws credentials --role`,
which tries this broker first; for a fenced role the agent does not stand for it
first asks `canopy aws request --role <name> --reason "..."`, and a workspace owner approves it with a passkey.
**A sealed grant never passes through canopy-web usable** (`apps/agents/aws_sealed.py`): the approver's browser
makes the session with the role's own key and seals it to the machines that run the agent, and `canopy aws
credentials` opens it with the box's key (`POST /api/agents/{slug}/aws-credentials/sealed`); a standing agent's
box holds the role key sealed to it and asks STS itself. **A turn user cannot open one itself** (the KMS broker is
hidden from it, because it would derive for everything sealed to the runner), so the AWS broker does, on
`{"op": "open_session"}`: only a value sealed as an approved grant's AWS session, and only once AWS
(`GetCallerIdentity`) says it is a session of that role named for the caller's own agent
(`aws_broker.answer_open_session`). It opens only the sealed value it is handed and keeps nothing, and canopy-web
hands that value only to the conversation the grant belongs to; the CLI never writes a grant's keys to its cache
(only a standing role's). Set up and migration: `docs/runbooks/aws-sealed-keys.md`.

### The job broker (`canopy-job-broker`)

A runner runs under `NoNewPrivileges`, so `runner/ec2/job_broker.py` (root, uid from `SO_PEERCRED`) starts a
plain job as `canopy-job` in a sandboxed unit; no request can name a path, a user or a property. What it
isolates is in its module docstring and [runner-jobs.md](runner-jobs.md); how a job is written is in
[runner-flags-and-schedules.md](runner-flags-and-schedules.md) § Plain jobs; the self check that must print PASS
on a real box first is in [deploy.md](deploy.md).

### The turn broker (`canopy-turn-broker`)

Runs each agent's turns as a user of its own (`ct-<runner>-<agent>`) instead of the runner's user, which
holds the box's vault key. `runner/ec2/turn_broker.py` (root, uid from `SO_PEERCRED`)
makes the agent's user and starts the turn's relay as it in a unit that cannot see the brokers, the runners'
config or any runner's home; the turn's environment goes to a file only that user can read, which the relay
removes before it starts anything. The runner reads the turn's folders through an ACL. It is on for every runner but a
sensitive-data one, unless an administrator switched it off (`box_features`, below), which reaches the runner as
`RUNNER_TURN_USERS=1` (`cloud_runner.TURN_USERS`). On, a turn that cannot run as its agent's own user does not run (`cloud_runner.TurnUserError`): the
runner waits for a broker that is being replaced (`_ask_turn_broker`), and otherwise fails the turn with the reason
before any session starts, so canopy-web queues it again.

What a turn leaves in its own attempt is that turn's word. The runner opens only the attempt's own plain file, never
a link (`cloud_runner._Attempt`), takes whose attempt it is from where it is, stops it only through the broker, and
keeps its own notes elsewhere. The broker's parts are the `turn_*.py` files beside it, and what it shares with the job and
AWS brokers (the socket, one request, the unit) is `broker_base.py`. Together they are one bundle (`turn_broker.BUNDLE`): the unit names all of
its code, and a box replaces it when any file differs (`cloud_runner.turn_broker_stale`). Every broker, the KMS one too,
records each use and refusal, and root sends those to canopy-web's log: [logging.md](logging.md) § What a machine's root brokers did.

A turn user sees a **mirror** of its runner's home (`turn_folders.mirror_binds`): its own writable home mounted at
the runner's home path, and in it only what is that agent's or that turn's, at the runner's own paths, so a
worktree's gitdir and a transcript's cwd read the same to both.

- **Two clones of the agent's repo.** Git runs what a repo's config and hooks name, so nobody runs git where another
  user can write. The runner's clone (`~/agents/<slug>`) is its own: it pulls there, sets the agent up and installs plugins
  (the agent's own and those other agents load) from there, and a turn sees it read-only at `/run/canopy-agent-clone`. The
  agent's is on root's side (`turn_folders.own_clone`), mounted in its turns at `~/agents/<slug>`, and takes its commits from
  the runner's. Every git command in the agent's clone or a turn's worktree is `agent_git.py`, run by the broker's `git` op
  as the agent's user with no network. A machine that had one clone between them splits it at the next daemon start
  (`cloud_runner.take_back_agent_clones`).
- **The agent's folders, adopted** (`turn_folders.adopt`, asked by the runner before the spawn,
  `cloud_runner.turn_user_adoptions`): the worktree the turn runs in (a chat's session, or the
  turn's own when no chat is behind it), that cwd's Claude transcripts, its gog home, `~/.<slug>`, its lent
  logins, connections and coaching ledger under `~/.canopy`, and the turn's attachments are moved to `/var/lib/canopy-turns/<runner>/agents/<slug>/` (closed to everyone but
  the agent's turn user and its runner), a symlink left where each was (the runner goes on using the same paths), with an ACL for the agent's turn user and the
  runner. Every step opens its folder without following a link, root shares a tree by files it holds open rather than by
  path (`turn_folders.grant_both`; a file with a second name only when it is the turn's own), and every mount's source is on
  root's side, so neither a runner nor a turn can point root, or a mount, into another home. Only this turn's session is mounted, never
  another of the agent's. The agent's own sweep names its idle chats and root takes their links away
  (`turn_upkeep.let_go`) and, a day later, the folders. `--release <runner> <slug>` moves them all back. Claude Code makes its files 0600,
  which masks the ACL, so the turn's relay opens them again (`cloud_runner.open_to_runner`). The runner reads a transcript
  only as a plain file below its project's folder, every step opened without following a link (`canopy_transcript.files`).
- **`/tmp`** is the conversation's own, kept between its turns (`turn_folders.tmp_binds`, `gc_tmp`).
- **Read-only:** the box's shared toolchain (below) first on PATH, with a command named by a path in the
  runner's home swapped for the shared copy; Playwright's shared browsers; the runner's plugins, plugins'
  `node-deps`, uv's Pythons, `settings.json` and the plugin records, through a hard-link farm root makes under
  `share/` by `cp -al` run as the runner (never `plugins/data/<plugin>/` itself), with each agent's plugin marketplace copied
  as its manifest and installed plugins (`_farm_manifests`); and the turn's own files
  (`CANOPY_AGENT_ENV_FILE`, `CANOPY_CALLER`, `--mcp-config`, its canopy login, a colleague's, its chat's
  key: `turn_login_paths`), copied in as the runner and taken over by root.
  Only that runner may pass into `share/`; a turn has its farm mounted.
  A farm no running turn has mounted is removed by the broker's own minute loop, one a pass (`prune_farms`).
  `/run/canopy` is an empty tmpfs; the runner's token, state and gog secret stay out of sight.
- **Its own download caches** are trimmed, and its old work folders swept in a sandbox (`sweep_home`), at most hourly, as the agent's own user, while it has no process (`trim_caches`).
- **Egress:** on a locked runner (root's `egress.state.json`; no record counts as locked) the turn user may
  reach only its runner's proxy, in the broker's own chain (`CANOPY-TURN-EGRESS`), set at each spawn and
  every minute, each time in one load that replaces that user's rules or leaves them as they were. A rule that will not
  go in refuses the turn user.
- **Processes and IPC:** a turn sees no other user's processes (`ProtectProc=invisible`) and has message queues and
  System V shared memory of its own (`PrivateIPC`).
- **Its name:** `broker_base.turn_user`, a hash when it would be too long. Two agents whose names read alike never share
  a user: its home says whose it is, and the second agent's turn is refused (`turn_users.ensure_user`).
- **Who:** every agent's full-profile turns. A turn with no agent (work in a repo) stays the runner's: a turn user, its
  folders, its clone and the credentials it may ask for all hang off an agent's name. A
  confined or sensitive-data turn stays the runner's. One whose Claude login is a folder of the runner's fails: that
  runner's logins must be tokens.
  A chat that has both kinds of turn gives the runner's a folder of its own (`<session>-r`). The `turn_users` check
  counts, per agent, the last day's turns that ran as their own user and those left to the runner by design (one with no agent under `(no agent)`), and turns
  amber for any that could not run.
  A turn with no plugins to give it is refused (`plugin_share`): canopy's gating guard is one of them.

Running it, and what to do when a box's self check fails: [`docs/runbooks/turn-users.md`](../runbooks/turn-users.md).

### The shared toolchain (`canopy-shared-env`)

Without it every runner user keeps its own uv, gog, Claude Code, ACP adapter, tsx, canopy CLI and Playwright
browsers (~10 GB a home, the same bytes in each), and a turn user can see none of them.
`runner/ec2/shared_env.py` (root, a timer) builds them ONCE under `/opt/canopy-shared`, from public sources
only (release checksums checked), with every package manager and install script run as an unprivileged
build user (`canopy-shared-build`). Each build is a generation, `gens/<id>/`, made `current` only when whole
and passing its audit (root-owned, nothing group/other-writable, no setuid, no hard link out of the tree);
the previous one is kept. Same inputs as `current`: nothing is built. Browsers go in `ms-playwright/` for the
Playwright versions runners' plugins pin and the newest three the checked-out repos pin (`repo_playwright_versions`), and root installs the Ubuntu packages they need (`install-deps`'s
names, run by root's own apt-get). It rebuilds hourly when a pin moves, and within a minute when a runner's
canopy plugin is newer than its canopy CLI (`turn_upkeep.keep_canopy_in_step`): canopy refuses to send email
from an older CLI. A Refresh asked of any runner on the box starts one too: root reads `refresh_requested_at` with
the egress answer (`apply_egress`), one build per ask. A turn user's PATH names `current/`, so a running turn gets the new CLI too. `shared_env.py --check` says what is current and whether it is sound.

On unless switched off from canopy-web (below), or with `RUNNER_SHARED_ENV=1` in box.env whatever canopy-web says
(`cloud_runner.install_shared_env`). Each runner puts the
generation's `tools/` (all of it but the canopy CLI, which a runner keeps in step with its own plugin) first
on PATH, `bootstrap_agents.sh` stops updating a Claude Code of its own, and the runner reads root's
`/opt/canopy-web` instead of keeping and fetching an updater clone of its own. The copies already in runners'
homes are left where they are: removing them is the step after a box has run on the shared toolchain.

### Switching them off or on from canopy-web (`box_features`)

Both are on for a cloud runner with nothing set (`box_features.DEFAULT`). A runner administrator sets them for ONE
runner of a box with `PUT /api/harness/runners/{id}/box-features` (`{shared_env, turn_users}`, audited;
`apps/harness/box_features.py`), so neither needs a shell on the box. Agents have none: the fleet's IAM
guardrail (`labs-jj-agent-readwrite-fleet-deny`) denies them SSM, instance changes and runner stacks. Root
reads them with the egress answer (`box-egress`'s `features`) every minute (`cloud_runner.box_for_runner`)
and applies them: that runner's env is rewritten and it restarts while it carries no turn, or, busy with
turns a handoff carries (`runner_hands_off`, the markers the updater reads), its supervisor hands off at once
and the next daemon starts with the rewritten env file while the turns run on (a lock change still waits for
idle: its rules could cut a running turn off). A busy fleet member is rarely idle, so waiting for idle alone
left a switch unapplied for hours. A fleet's owner sets the same for every machine of the fleet at once,
the ones that join later included: `PUT /api/harness/runner-fleets/{id}/box-features`
(`RunnerFleet.box_features`, the fleet's own tree only), and each other tree the fleet serves has the same for its
runners, `PUT /api/harness/runner-fleets/trees/{id}/box-features` (`RunnerFleetTree.box_features`), set by the tree's
owner or an admin of its root workspace. A runner's own setting, once made, is what counts for
that runner, so one member can be ahead of or behind its fleet. The box-wide pieces (the toolchain's timer, the turn broker) are installed when any runner needs
them. They only switch pieces on (box.env stands). When canopy-web cannot be read, or its answer leaves a runner out,
that runner keeps what was last applied (`cloud_runner.feature_env_for`). Where nothing was ever read, turn users are on
if the runner's agents have users on the box; otherwise the runner works without them and its `turn_users` check is
amber until root has read its settings.

**A sensitive-data box takes neither from canopy-web, and always has the shared toolchain** (`box_for_runner`): its
egress lock closes the npm registry, so nothing its runner does can install a newer Claude Code, and root's build is
the only way it gets one. The lock is unchanged: root and the build user are outside it, the runner reads the result
and cannot write it. It builds no browsers there (`shared_env.json` `browsers: false`), and never has turn users.

The box then checks itself: with turn users on, root runs the self check (`turn_self_check.py --due`,
`canopy-turn-self-check.service`, started every minute, a no-op unless due) when what it tests changed (the
broker, `cloud_runner.py`, the shared toolchain, the runner's env), every 6 hours, and every 30 minutes while
failing. It leaves the result in `/opt/canopy-runner/turn-self-check/<runner>.json`, which the runner reports as
its `turn_users` check (amber once the last self check is 12 hours old), and the toolchain's last build as `shared_env`.

### The Claude Code a turn runs on

Every ACP turn runs on the machine's own `claude`, never on the one the ACP adapter bundles (an adapter
pins an Agent SDK that pins a Claude Code, so its bundled CLI is as old as the adapter pin).
`canopy_acp.AcpAgent` sets `CLAUDE_CODE_EXECUTABLE` to it when it is at `CLAUDE_MIN_VERSION` or newer
(`runner/packaging/versions.json` `claude_code.min_version`); below that, the turn falls back to the bundled
CLI and the runner's `claude_cli` health check fails with the reason. A cloud box keeps its `claude` current on
every runner start (bootstrap's `ensure_claude_current`, or `shared_env.py` on a shared toolchain), 48 hours
behind Claude Code's releases and only onto one that passes a start check; a laptop's updates itself. Versions, bumps and rollback: `docs/runbooks/upgrading-the-runner-stack.md`.

### Claude artifacts in every turn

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

## Opted-in projects (`ProjectOptIn`)

Canopy is opt-in per repo, and the choice is part of the person's account
(`apps/harness/models/runner.py::ProjectOptIn`, `GET|PUT /api/me/canopy-projects/`), never config on a box:
**every repo** (`everything`) or **only the repos named** (`projects`); with no row the answer is nothing.

- **One gate.** `Runner.project_names()` is what the box holds (`observed_projects()`, its own report) ∩
  what its OWNER opted into (`Runner.opts_in`). Every repo-turn route (`runner_target_q`, the workspace
  order, project chats, a pinned repo turn) and the usage scan's `scope` read it. A runner with no owner
  opts into nothing.
- **The box reports only what canopy wants**: the heartbeat reply's `report_projects`
  (`session_sync.report_projects`) is what the runner filters its session report by, before reading any
  tail or dialog. Mirroring follows: `session_sync.session_home` files no new session from a repo outside
  the opt-in, and a session mirrored before its repo left the opt-in stays but ships nothing more.
- **Agents are always canopy.** An agent's own repo is checked against `observed_projects()`
  (`cannot_serve`, the inherited order), never the opt-in.
- **Each repo belongs to workspaces.** `ProjectOptIn.workspaces` is `{repo: [slug, …]}` and covers the
  workspaces below each slug; a repo never assigned belongs to the home workspace of the box holding it, so
  enrolling a box in a second tree carries no repo there. `Runner.offers_project_in(repo, workspace)` is the
  question for repo work (held, opted in, assigned); a chosen box asks `project_assigned_to`
  (`canopy_sessions.placement`). It does not touch mirroring, usage, or an agent's repo.
- **What a person sees of a box's repos** is `runner_repos.annotate_for_caller`: to someone who does not
  administer the box, `capabilities["projects"]` and `GET /runners/{id}/projects` show only repos it offers in
  their workspaces, so `capabilities["projects"]` is never a list of what someone can start.
- A person who pairs a box starts at nothing until they choose; the `canopy_projects_off` alert
  (`apps/harness/alerts/project_opt_in.py`) tells them.
- **The canopy plugin needs no gate.** Its Claude Code hooks act only inside a canopy turn, an agent session
  or a direct turn; elsewhere they write local files only and send nothing to canopy-web.

## Adding a repo to a laptop (`RunnerProjectRequest`)

A laptop runs an agent in the emdash project named after its slug, and routing skips a laptop without one
(`routing.cannot_serve`, `InheritedOrder.missing_repo`). A person can ask the laptop to make that project
from canopy-web. The flow is in the module docstrings of `apps/harness/runner_projects.py` (the ask) and
`runner/canopy_runner/canopy_runner/add_project.py` (the box). Rules the code relies on:

- One row per (runner, project name), re-armed by asking again; the runner's owner or a runner admin only;
  laptops (`kind=emdash`) only, since a cloud box clones its agents itself (`cloud_runner._ensure_agent_clone`).
  Name and URL are validated on both ends (`NAME_RE`, `REPO_URL_RE`): they become a folder name and a
  `git clone` argument.
- Delivery is durable: pending asks ride the heartbeat reply as `add_projects`; `runner.wake` only makes the
  box beat sooner. The box never writes emdash's DB.
- The outcome is `added` when the project shows in the box's heartbeat report (observation discharges an ask
  whoever made the project), else `failed` with the box's reason; a failure never marks the runner not-ready.
- A repo that is not an agent's also needs the owner's opt-in before repo work routes to it.
- An ask may carry `path`, a folder already on the laptop ("Use a folder I already have"). The box uses it
  only if it is a checkout of the same repo, never clones into it, and fails the ask with what the folder
  holds otherwise. Without `path` it downloads a fresh copy. Nothing is downloaded without that click.
- The runner's Settings tab (where the runner app's Settings… lands) lists the agents the laptop serves
  under "Agents on this computer" (`runner_projects.agents_for`: its own-order and inherited-order agents),
  Ready or Not set up, for its owner or a runner admin. Suggested folders come from the cwds of the owner's
  recent sessions whose path names the repo (worktrees left out); they are hints the box still checks.

## A stored agent on a runner

A stored agent's definition is a git repository canopy-web hosts, not a GitHub repo. A runner's clone of it
has canopy's origin (its `definition.git_url`, `<base>/git/<workspace>/<slug>.git`, which the canopy CLI
fetches with the box's own token in a header; or `canopy://<workspace>/<slug>` from a CLI that unpacked an
archive) and HEAD on `origin/main`, so everything downstream of a clone is unchanged. The server half is
`apps/harness/stored_agents.py`. Rules:

- **The claim says so.** `ClaimedTurnOut.definition` is `{source: "stored", revision, root_sha256}` for a
  stored agent's turn, `{source: "repo", …}` for a repo agent's, and null for a turn with no agent. A stored
  agent's turns get no GitHub identity (`turn_github_token` answers 409) and no `CANOPY_AGENT_REPO`.
- **Cloud box:** `canopy agent prepare --runner` clones it (`cloud_runner._ensure_stored_clone`, also over a
  GitHub clone of an agent converted since), and `canopy agent sync --runner` replaces `git pull`
  (`cloud_runner._sync_stored_clone`, reached through `_fetch_clone`): the box never runs git against
  canopy's origin itself (`cloud_runner._is_canopy_origin`). A turn never runs without the clone or on a
  canopy CLI too old to sync one: it fails saying to update canopy (`cloud_runner.StoredAgentError`). Any
  other failed sync runs the last synced revision and turns the `clones` check amber, as a failed pull does.
  Confined turns work the same way: no credential is involved.
- **Exported to GitHub since:** the claim says `source: "repo"` while the box's clone still has canopy's
  origin, so the clone is moved aside to `WORK_DIR/retired-clones/` (its ignored files kept) and the agent
  is cloned again from GitHub with the turn's identity (`cloud_runner._retire_stored_clone`). A server that
  says nothing about the source leaves a canopy clone as it is.
- **Laptop:** the checkout is `~/.canopy/agents/<slug>`, brought to the live revision before a new session
  is cut from it (`runner/canopy_runner/canopy_runner/stored_agents.py::ensure_checkout`). Where emdash is
  on the box, that checkout is also the agent's emdash project, named after its slug: the runner adds it
  through emdash's Add Project dialog the first time a turn needs it and checks emdash's DB for it after
  (`stored_agents.py::ensure_emdash_project`; a project of that name at another folder is refused, never
  driven). emdash then drives the agent's new and confined turns exactly as it drives a repo agent's, with
  the same caller pointer, profile and native permission rules. Only an emdash-runtime box without emdash
  runs a stored agent's new thread headless (`desktop.maybe_execute`), and a caller's confined turn never
  runs headless. Routing never refuses a laptop for lacking the project (`routing.cannot_serve`). A laptop
  whose runner predates this does not report `stored_projects` on its heartbeat and is never handed a
  stored agent's confined turn (`apps/harness/clis.py::laptop_cannot_confine_stored`); it waits for a
  runner that can take it. Once exported, the agent is a repo agent and runs in its emdash project like
  any other.

## An agent's state document

`AgentStateDocument` is one JSON document per agent, a backup on canopy-web that the agent writes after each
change and reads only when its local copy is missing. canopy-web never looks inside it; it is not an analytics
input. Who may read and write, and the versioned write, are in the docstrings of `apps/harness/agent_state.py`
and `apps/harness/api_agent_state.py`. The security rules: a colleague's turn can write and cannot read (a
read returns everyone's records); a stored token of the agent's login, a session-scoped login on a laptop, a
finished or confined turn and a caller token are always refused; everyone else gets the 404 of a missing
agent. MCP serves it like any route and the call log records argument names, never the document; an agent
keeping people's records should deny-rail the tools for its model so only its script reads the document.

## A runner leaving (rotating a machine)

To terminate a box without losing anyone's work, mark it leaving (`POST /api/harness/runners/{id}/leave`,
`RunnerLeave`; the flow is the docstring of `apps/canopy_sessions/runner_leave.py`). What an agent must
not break:

- **A leaving box claims nothing new** (`claim_next_turn`, above the pin like the pause): only turns of the
  sessions it keeps, and it finishes the turns it holds. No placement or pin chooses it
  (`placement._placeable_runner`, `turn_gates.resolve_pin`; `placement="wait"` on a session there
  pins nothing, so the turn follows the session), and `turn_reach` reads a turn of a session on it as
  waiting behind that session's running turn, then behind the transfer. It is not the fleet's `power`,
  which the scaler owns.
- **No turn stays pinned to it**: every drain releases each queued pin to the box except the kept
  sessions' (`runner_leave.unpin`) — a chat turn follows its session's binding, any other turn goes
  back to its routing. That also closes the race of a send that read the binding before a move committed.
  Two kinds are cancelled instead (`runner_leave.cancel_stale`): a readiness drill of the box (and no new
  one starts, `drills.start_drill`), whose run elsewhere would report this box ready; and the turn of a
  transfer still on its way ONTO the box, which would otherwise follow the session to the next box with a
  snapshot meant for this one (the handoff keeps it for `restore_late`).
- **A session moves only when no turn drives it** (`placement.busy_reason`): idle ones when the leave
  starts, a busy one when its turn ends (`turn_close.close_turn` → `runner_leave.after_turn`) or on the
  clock's `canopy_sessions.runner_leave` job. Each move is an ordinary transfer under the leave's
  starter, so the handoff carries the work and a message sent meanwhile runs on the target after it.
  A session the box no longer reports is the leave's too when a message waits on it.
- **An idle session moves without waking its agent** (`quiet` → `handoff._park`; a vanished box's too). No
  transfer turn is made: canopy-web holds the snapshot, so the old box may close the task and go. The next
  turn enqueued in the session (`handoff.wake`, from `enqueue_turn`) makes the transfer turn first and waits
  behind it. While parked the snapshot is the only copy: every turn of the session is held
  (`routing.transfer_held_q`), a second move takes the same handoff along (`handoff._retarget`), and the
  archive goes after `ARCHIVE_KEEP` like any other (the agent is then told so). Cut-off runs, sessions with a message waiting, sessions
  an agent's own thread may continue (`handoff._agent_thread`; a one-off dispatch's may not), and moves a person asks for start at once.
- **Moving is not reading** (`runner_leave._authority`): emptying a box you administer moves every session
  on it, the ones you cannot read included. You see none of it (the report counts it without a name, its
  `TransferRequest.mover_cannot_read` row keeps no brief), the target must serve the session's own
  workspace (`runner_leave._in_its_tree`), its turn there runs as the session's own person, and that
  person is told (`apps/canopy_sessions/attention_moved.py`). A sensitive conversation, one whose content
  was deleted, and a plain transfer still need someone who may read it (`access.may_move`).
  A restore that failed is part of the move: the box's administrator may retry it
  (`POST /api/canopy-sessions/{id}/handoffs/{handoff}/restore`, the handoff id from the leave's
  `work_left`) for a handoff that leave made (`runner_leave.may_retry_restore`). The answer carries no
  content (`handoff.content_free_summary`), the turn runs as the session's own person, the retry is
  recorded as theirs (`session.restore_retried`), and the person is not told again.
- **Running work gets a time limit** (`RunnerLeave.deadline`; `time_limit_minutes` on the route, default
  `RunnerLeave.DEFAULT_TIME_LIMIT_MINUTES`, 0 for none). Starting a leave again keeps the running deadline unless it names a limit, which
  then counts from now. Past it, `runner_leave._cut_off` stops what drives each session
  (`control.cut_off_session`, which leaves queued messages alone), and the session moves only once the box
  has reported the run stopped: its files are never packed while the agent writes, and a run that ended
  only because its lease lapsed is refused until a person retries. A stop is asked again every
  `STOP_RETRY` and refused after `STOP_GIVE_UP`; if that run ends later the session still moves. Only a
  session that can move right now is stopped, and only once the box, asked while the run goes on
  (`apps/canopy_sessions/pack_checks.py`, `POST /runners/{id}/pack-checks`), could pack its files whole: a run
  whose work would not survive the move is left to finish, and asked about again. A box whose code does not
  answer (`capabilities.pack_check`) is not asked. One that then stays (the leave is cancelled, its target
  went away) carries on where it is.
- **A session that was cut off carries on, for whoever it was for** (`apps/canopy_sessions/carry_on.py`,
  `SessionHandoff.carry_on`): its turn on the target says the run was stopped part way and to check what
  was already done before repeating an outside step. It names what stopped with it (steps, background commands,
  subagents: `carry_on.under_way`), and that no person refused the last step, as the CLI records a stop. It keeps the stopped run's asker, access profile,
  trigger and agent task (`carry_on.as_run`), never the authority of whoever started the leave. It is not
  another occurrence of a schedule, a stopped run raises no failure and no debugger, and what ends with a
  turn must ask `harness.services.cut_off_for_move` first (an agent task and a brain run do). An idle
  session keeps the brief that reports and waits.
- **Waiting for a person is not work in progress**: a session blocked on a question
  (`carry_on.question_of`, no subagent running) is cut off and moved at once, whatever the limit, and asks
  again on the target.
- **Never cut off**: a sensitive conversation (its files are never packed), a plain job, and a turn with no
  open session. They run to their end and the box waits.
- **Closing is the housekeeping's call, never the leave's**: a session the orphan reaper or the turn-end
  settle would close now is closed by them; one with a message waiting is always moved.
- **A session that cannot move is refused once and kept**, with the reason, and the box keeps serving it;
  starting the leave again retries it (and keeps `started_at`). A leave to any runner with none online
  right now waits rather than refuses.
- **`done` is the only signal that the box can go**: nothing remains or runs, no queued turn is pinned to
  it, and it owes no handoff — counted over every transfer off it, whenever it began
  (`runner_leave.owes`): a pack or close still due, or a task that kept the only copy of its work. So an
  old `KEPT` or close-pending handoff off the box keeps `done` false until it is resolved from its
  `transfer_left_open` alert — on purpose: terminating the box would lose that work.

## Retiring a runner (`apps/harness/retirement.py`)

Every path that retires a runner calls `retirement.retire`: the retire route (`down.sh`, Settings), a
fleet member whose instance left its group (`fleets._retire_gone`), a computer's key holder. What it
does to each table pointing at a runner or its device key is one list, `retirement.RULES`: what the
runner could reach or be routed goes (assignments and workspace orders, vault attachments, its keys'
vault copies, keeper refusals, access tokens, its turns' logins); work waiting on it is cancelled (a
pinned turn, a pending transfer onto it) and, for a gone machine, what it was running is requeued; its
identity stays (device keys, credential list, admins, flags), so `unretire` brings back the same
runner, and history stays. `tests/test_runner_retirement.py` fails for a table that points at either
and has no rule. `retirement.sweep` (the off-request clock, every 5 minutes) applies the same removals
to every retired runner, so nothing a path ever left behind, or a later path forgets, outlives it.

Why a box cannot open the vault holding its Claude credentials is `GET …/vault-diagnosis` (owner or a
runner administrator; `runner_vault_diagnosis.diagnose`): per vault, whether it serves the runner, each
of its device keys (which signs in now, which holds a copy at which key version, whether the copy opens
with it) and one sentence. The box can only say a layer did not open; its `claude.vault` check carries
the CLI's reason and points there.

## Which canopy a runner runs

The heartbeat reports `health.canopy_version` (`canopy --version`) and `canopy_plugin_version`
(`runner/ec2/cloud_runner.py::health_report`, `runner/canopy_runner/canopy_runner/cli_refresh.py::versions`);
the runner row serves them with `canopy_behind` against `Runner.expected_canopy_version`
(`RunnerOut.resolve_canopy_behind`). Unknown is null, never behind.

## Which agents a box may hold

`apps/agents/holding.py::runner_may_hold_agent(runner, agent)` (re-exported as
`agents.services.runner_may_hold_agent`) is true only when the runner's OWNER is one of the agent's admins
(`Agent.is_admin`: the owner, a workspace owner, or an `AgentAdmin`). A box running an agent holds its
prompt, its caller's token, its secrets and its owner's GitHub identity, so this gates the claim (agent turns
AND chats with the agent), credential resolve, the per-turn GitHub token (re-asked at issue, since an owner
can be demoted mid-turn), pins (which also need the pinner to be an agent admin or that runner's admin,
`access.may_pin_runner`), and every routing write (runner list, source rules, actor routes). Do not let a
runner-assignment row be the trust boundary: a workspace editor writes those rows. A teammate whose laptop
should run an agent's work needs an admin grant on that agent. An agent's own canopy login is not a holder.

A **sensitive-data box is dedicated**: one with a declared `sensitive_data` flag OR reporting a `data_mode`
(`runner_requirements.is_sensitive_data_box`, either alone, unlike `in_force`, which needs both) holds only an
agent with a `data: sensitive` host site, whoever owns it, so no other agent's full profile, secrets or GitHub
identity shares a box with a sensitive conversation. Guarded by `tests/test_sensitive_data_box_is_dedicated.py`.
