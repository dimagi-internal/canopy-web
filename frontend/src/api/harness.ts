// Harness API client — the runner registry and turn lifecycle. Separate from
// ./agents because a Runner is not an agent: the harness is framework tier and
// the agent surface is product tier (see ARCHITECTURE.md).
import { apiV2, WORKSPACE_HEADER } from './client.v2'
import type { components } from './generated'
import { ensureOk, unwrap } from './problem'

export type RunnerOut = components['schemas']['RunnerOut']
export type TurnOut = components['schemas']['TurnOut']


// openapi-fetch's Readable<T> helper degrades `readonly Foo[]` into an
// ArrayLike-shaped object (numeric index + length, no Symbol.iterator) — see
// ./agents.ts's toPage comment for the full explanation. That reaches INTO a
// runner too (`flags`, `known_flags`), so a response row does not type-check as
// RunnerOut although at runtime it is plain JSON with real arrays. This is the
// one place that says so; every runner-returning call goes through it.
function toRunner(row: unknown): RunnerOut {
  return row as RunnerOut
}

// The last fleet read, whoever made it. The list is the caller's fleet, not a
// workspace's (/api/harness is not tenant-rewritten), and it takes the server 1-3s,
// so a page that only needs it to be roughly current (the chat's offline banner)
// reuses one a poller such as /ide just made instead of asking again per chat.
let lastFleet: { at: number; rows: RunnerOut[] } | null = null
// The read in flight, shared: /supervisor and the sessions list it embeds both
// ask for the fleet as they mount, and two 1-3s reads of one list is one too many.
let fleetInFlight: Promise<RunnerOut[]> | null = null

export function listRunners(): Promise<RunnerOut[]> {
  fleetInFlight ??= readFleet().finally(() => {
    fleetInFlight = null
  })
  return fleetInFlight
}

async function readFleet(): Promise<RunnerOut[]> {
  const res = await apiV2.GET('/api/harness/runners/')
  // Array.from rebuilds a real outer array; toRunner is the per-row step above.
  const rows = Array.from(unwrap(res, 'listRunners'), toRunner)
  lastFleet = { at: Date.now(), rows }
  return rows
}

/** The fleet as last read, if that was within `maxAgeMs`; else null. */
export function recentRunners(maxAgeMs: number): RunnerOut[] | null {
  return lastFleet && Date.now() - lastFleet.at <= maxAgeMs ? lastFleet.rows : null
}

/** One runner, as its row in `listRunners` (the same visibility and flags). */
export async function getRunner(runnerId: string): Promise<RunnerOut> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/', {
    params: { path: { runner_id: runnerId } },
  })
  return toRunner(unwrap(res, 'getRunner'))
}

// Retire a runner — permanent (re-pairing mints a fresh row). The supervisor's
// in-place resolve for a decommissioned runner stuck on a non-main branch.
// Refused (409 `sole_holder`, its body a SoleHoldings) while this runner alone can
// open some secrets, until `acceptLoss`.
export async function retireRunner(runnerId: string, acceptLoss = false): Promise<void> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/retire', {
    params: { path: { runner_id: runnerId }, query: { accept_loss: acceptLoss } },
  })
  ensureOk(res, 'retireRunner')
}

export type SoleHoldings = components['schemas']['SoleHoldingsOut']

/** The secrets nobody could open once this runner's whole machine is gone: names, never values. */
export async function getSoleHoldings(runnerId: string): Promise<SoleHoldings> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/sole-holdings', {
    params: { path: { runner_id: runnerId }, query: { machine: true } },
  })
  return unwrap(res, 'getSoleHoldings') as SoleHoldings
}

// Park a runner without decommissioning it — the remote half of the box's local
// ~/.canopy/PAUSED sentinel, which only someone sitting at that machine (and in
// that macOS account) could ever drop. This is the phone's version of that
// toggle. Both return the updated runner so the caller re-renders from the
// server's value rather than guessing at it.
export async function pauseRunner(runnerId: string, note = ''): Promise<RunnerOut> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/pause', {
    params: { path: { runner_id: runnerId } },
    body: { note },
  })
  return toRunner(unwrap(res, 'pauseRunner'))
}

export async function unpauseRunner(runnerId: string): Promise<RunnerOut> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/unpause', {
    params: { path: { runner_id: runnerId } },
  })
  return toRunner(unwrap(res, 'unpauseRunner'))
}

export type CredentialRecheck = components['schemas']['RunnerCredentialRecheckOut']

/** "Check again": after a subscription's usage was reset, the runner tests its Claude
 *  credentials now instead of waiting for the reset it recorded. A cloud runner (and
 *  every runner on its account list) asks within `within_seconds` and lifts its own
 *  cap pause if one answers; a laptop's usage-cap pause is lifted. */
export async function recheckRunnerCredentials(runnerId: string): Promise<CredentialRecheck> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/credentials/recheck', {
    params: { path: { runner_id: runnerId } },
  })
  return unwrap(res, 'recheckRunnerCredentials') as CredentialRecheck
}

// The session runtime a laptop runner opens NEW sessions in.
// The runner picks it up off its next heartbeat; live sessions stay where they are.
export type RunnerEngine = 'emdash' | 'claude-desktop' | 'claude-cli'

export async function setRunnerEngine(runnerId: string, engine: RunnerEngine): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/engine', {
    params: { path: { runner_id: runnerId } },
    body: { engine },
  })
  return toRunner(unwrap(res, 'setRunnerEngine'))
}

// Make a runner its owner's PRIVATE runner: no fleet work, only
// what its owner puts on it and the direct sessions on it. (Running as a lower role is
// a property of a turn — `acts_as` on it — not of a machine.)
export async function setRunnerPrivate(runnerId: string, isPrivate: boolean): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/private', {
    params: { path: { runner_id: runnerId } },
    body: { private: isPrivate },
  })
  return toRunner(unwrap(res, 'setRunnerPrivate'))
}

// Dedicate a runner to a list of agents: it then runs only their turns and chats.
// [] lifts the restriction. Owner or a runner administrator.
export async function setRunnerOnlyAgents(runnerId: string, agents: string[]): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/only-agents', {
    params: { path: { runner_id: runnerId } },
    body: { agents },
  })
  return toRunner(unwrap(res, 'setRunnerOnlyAgents'))
}

export type RunnerOnlyAgents = components['schemas']['RunnerOnlyAgentsOut']

// The agents a runner is allowlisted to now, and every agent it could be.
export async function getRunnerOnlyAgents(runnerId: string): Promise<RunnerOnlyAgents> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/only-agents', {
    params: { path: { runner_id: runnerId } },
  })
  const out = unwrap(res, 'getRunnerOnlyAgents')
  return { agents: Array.from(out.agents), choices: Array.from(out.choices) }
}

// The name people see for a runner. The box keeps the name it paired as.
export async function setRunnerName(runnerId: string, name: string): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/name', {
    params: { path: { runner_id: runnerId } },
    body: { name },
  })
  return toRunner(unwrap(res, 'setRunnerName'))
}

// Whether a runner takes only what is put on it (pins and the chats bound to it).
export async function setRunnerDirected(runnerId: string, directed: boolean): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/directed', {
    params: { path: { runner_id: runnerId } },
    body: { directed },
  })
  return toRunner(unwrap(res, 'setRunnerDirected'))
}

// Lock a runner's egress: its runners reach only canopy-web, the model, GitHub and
// `allow` (`.example.com` = every subdomain). A sensitive-data box is always locked; adding a
// host to one asks for a passkey (the API client answers `step_up_required`).
export async function setRunnerEgress(
  runnerId: string,
  locked: boolean,
  allow: string[],
): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/egress', {
    params: { path: { runner_id: runnerId } },
    body: { locked, allow },
  })
  return toRunner(unwrap(res, 'setRunnerEgress'))
}

// Ask a box to refresh itself (re-run its bootstrap: plugins, the canopy CLI,
// Claude Code, agent provisioning) at its next idle moment. Durable: the box
// reads `refresh_pending` off its own heartbeat, so this survives a dropped
// socket, and it stays pending until the box reports a newer bootstrap.
export type RunnerProjectRequest = components['schemas']['RunnerProjectRequestOut']
export type RunnerAgentCode = components['schemas']['RunnerAgentCodeOut']
export type RunnerProjects = {
  projects: string[]
  requests: RunnerProjectRequest[]
  can_add: boolean
  /** Each agent the laptop serves and whether it has its code (its owner or an administrator only). */
  agents: RunnerAgentCode[]
}

/** The emdash projects a laptop reports, and each ask to add one (pending/added/failed). */
export async function listRunnerProjects(runnerId: string): Promise<RunnerProjects> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/projects', {
    params: { path: { runner_id: runnerId } },
  })
  const body = unwrap(res, 'listRunnerProjects')
  return {
    projects: Array.from(body.projects),
    requests: Array.from(body.requests),
    can_add: body.can_add,
    agents: Array.from(body.agents ?? [], (a) => ({ ...a, suggested_folders: Array.from(a.suggested_folders ?? []) })),
  }
}

/** Ask a laptop to clone a repo and add it to emdash on its own: an agent's repo
 *  (`agent`, under its slug), or any repo (`repoUrl`, optional `name`). With
 *  `path`, it uses that folder already on the computer instead of cloning. */
export async function addRunnerProject(
  runnerId: string,
  ask: { agent?: string; repoUrl?: string; name?: string; path?: string },
): Promise<RunnerProjectRequest> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/projects', {
    params: { path: { runner_id: runnerId } },
    body: { agent: ask.agent ?? '', repo_url: ask.repoUrl ?? '', name: ask.name ?? '', path: ask.path ?? '' },
  })
  return unwrap(res, 'addRunnerProject')
}

/** Withdraw a pending ask, or clear a finished one. Never removes the emdash project. */
export async function deleteRunnerProjectRequest(runnerId: string, requestId: string): Promise<void> {
  const res = await apiV2.DELETE('/api/harness/runners/{runner_id}/projects/{request_id}', {
    params: { path: { runner_id: runnerId, request_id: requestId } },
  })
  ensureOk(res, 'deleteRunnerProjectRequest')
}

export async function refreshRunner(runnerId: string): Promise<RunnerOut> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/refresh', {
    params: { path: { runner_id: runnerId } },
  })
  return toRunner(unwrap(res, 'refreshRunner'))
}

// Dispatch a turn from the phone composer — to an agent OR a repo.
//
// An AGENT turn routes through the flat mount: the server derives the agent's
// single workspace, so there is nothing to disambiguate.
//
// A REPO turn's tenant is FIRST-CLASS — the turn is owned by a workspace, and the
// caller says which. `/supervisor` is not a tenant surface, so we pin the
// workspace explicitly via WORKSPACE_HEADER, which the v2 client rewrites onto
// /api/w/{ws}/harness/turns/ (the server gates membership there). No hidden
// default: the composer chooses the workspace (defaulting its VALUE to dimagi),
// so repo→workspace ownership stays explicit and survives into cloud/multiplayer.
export type UnclaimableTurn = components['schemas']['UnclaimableTurnOut']

/** Queued turns no online runner can claim — a silent stall unless surfaced. */
export type CredentialStatus = components['schemas']['RunnerCredentialStatusOut']

/** The runner's credentials, masked — kinds, names and whether each is set, never values. */
export async function getRunnerCredentialStatus(runnerId: string): Promise<CredentialStatus> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/credential/status', {
    params: { path: { runner_id: runnerId } },
  })
  return unwrap(res, 'getRunnerCredentialStatus') as unknown as CredentialStatus
}

/** One browser-driven re-authentication of a runner's Claude subscription. */
export type RunnerMint = components['schemas']['RunnerMintOut']

/** Ask a runner to start a sign-in. It runs the real `claude setup-token` under
 *  a pty and posts back the URL a human must open — canopy-web is only the
 *  relay, and never holds the PKCE verifier. Supersedes any stalled attempt. */
export type LoginSlot = RunnerMint['slot']

export async function startRunnerMint(
  runnerId: string, slot: LoginSlot = 'box', loginKey = '',
): Promise<RunnerMint> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/mint', {
    params: { path: { runner_id: runnerId } },
    body: { slot, login_key: loginKey },
  })
  return unwrap(res, 'startRunnerMint')
}

/** One credential in the runner's list, masked: a login, a token or an API key. */
export type RunnerCredentialEntry = components['schemas']['RunnerCredentialEntryOut']
export type CredentialKind = RunnerCredentialEntry['kind']

/** Add a login at the end of the runner's list and start signing it in. */
export async function addRunnerLogin(runnerId: string): Promise<CredentialStatus> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/logins', {
    params: { path: { runner_id: runnerId } },
  })
  return unwrap(res, 'addRunnerLogin') as unknown as CredentialStatus
}

export type RunnerVault = components['schemas']['RunnerVaultOut']
export type RunnerVaultEntry = components['schemas']['RunnerVaultEntryOut']

/** The runner's own vault for its Claude credentials (made and attached; the one it has, if any). */
export async function createRunnerVault(runnerId: string): Promise<RunnerVault> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/vault', {
    params: { path: { runner_id: runnerId } },
  })
  return unwrap(res, 'createRunnerVault') as unknown as RunnerVault
}

/** An account list: one list several cloud runners read, with a vault per workspace tree. */
export type RunnerAccountList = components['schemas']['RunnerAccountListOut']

/** The account lists you own. */
export async function listRunnerAccountLists(): Promise<RunnerAccountList[]> {
  const res = await apiV2.GET('/api/harness/runner-account-lists/')
  return unwrap(res, 'listRunnerAccountLists') as unknown as RunnerAccountList[]
}

/** Share a runner's own list as a new set: its entries and vault move onto it. */
export async function shareRunnerCredentials(runnerId: string, name: string): Promise<RunnerAccountList> {
  const res = await apiV2.POST('/api/harness/runner-account-lists/', {
    body: { runner: runnerId, name },
  })
  return unwrap(res, 'shareRunnerCredentials') as unknown as RunnerAccountList
}

/** Which set a runner reads: a list's id, or null for its own list again. */
export async function setRunnerAccountList(runnerId: string, setId: string | null): Promise<CredentialStatus> {
  const res = await apiV2.PUT('/api/harness/runner-account-lists/runners/{runner_id}', {
    params: { path: { runner_id: runnerId } },
    body: { account_list: setId },
  })
  return unwrap(res, 'setRunnerAccountList') as unknown as CredentialStatus
}

/** A token or API key whose value the caller seals into the runner's vault: the entry
 *  comes back with the name to seal it under, and holds no value on canopy-web. */
export async function addVaultedRunnerCredential(
  runnerId: string, kind: 'token' | 'api_key', name = '', cli: 'claude-code' | 'codex' = 'claude-code',
): Promise<RunnerVaultEntry> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/vault/entries', {
    params: { path: { runner_id: runnerId } },
    body: { kind, name, cli },
  })
  return unwrap(res, 'addVaultedRunnerCredential') as unknown as RunnerVaultEntry
}

/** Rename a token or API key. A new VALUE is sealed into the runner's vault in the
 *  browser (or by the box after a sign-in), never sent to canopy-web. */
export async function renameRunnerCredential(runnerId: string, key: string, name: string): Promise<CredentialStatus> {
  const res = await apiV2.PATCH('/api/harness/runners/{runner_id}/credentials/{key}', {
    params: { path: { runner_id: runnerId, key } },
    body: { name },
  })
  return unwrap(res, 'renameRunnerCredential') as unknown as CredentialStatus
}

/** Remove any credential; the box drops it on its next re-read. */
export async function removeRunnerCredential(runnerId: string, key: string): Promise<CredentialStatus> {
  const res = await apiV2.DELETE('/api/harness/runners/{runner_id}/credentials/{key}', {
    params: { path: { runner_id: runnerId, key } },
  })
  return unwrap(res, 'removeRunnerCredential') as unknown as CredentialStatus
}

/** The order the runner tries its credentials in: every key, first to last. */
export async function orderRunnerCredentials(runnerId: string, keys: string[]): Promise<CredentialStatus> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/credentials/order', {
    params: { path: { runner_id: runnerId } },
    body: { keys },
  })
  return unwrap(res, 'orderRunnerCredentials') as unknown as CredentialStatus
}

/** The current attempt, or null when none has been started. Polled while a
 *  sign-in is in flight: the URL appears only once the runner has the CLI up. */
export async function getRunnerMint(runnerId: string): Promise<RunnerMint | null> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/mint', {
    params: { path: { runner_id: runnerId } },
  })
  return (unwrap(res, 'getRunnerMint') as RunnerMint | null) ?? null
}

/** Hand back the code the human copied from Claude. Single-use: the runner
 *  consumes it once, and the minted token comes home out-of-band — it never
 *  passes through the browser. */
export async function submitRunnerMintCode(
  runnerId: string,
  code: string,
): Promise<RunnerMint> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/mint/code', {
    params: { path: { runner_id: runnerId } },
    body: { code },
  })
  return unwrap(res, 'submitRunnerMintCode')
}

export type OpenSignInRequest = components['schemas']['OpenSignInRequestOut']

/** Sign-ins your boxes are waiting on you to approve — the push's twin, for a
 *  phone that never showed it. Only ever the caller's own. */
export async function listMySignInRequests(): Promise<OpenSignInRequest[]> {
  const res = await apiV2.GET('/api/harness/sign-in-requests/mine')
  return Array.from(unwrap(res, 'listMySignInRequests'))
}

/** Across every workspace you are in: the page that shows them belongs to none. */
export async function listUnclaimableTurns(): Promise<UnclaimableTurn[]> {
  const res = await apiV2.GET('/api/harness/turns/unclaimable/mine')
  // Array.from for the same Readable<T> reason as listRunners above.
  return Array.from(unwrap(res, 'listUnclaimableTurns'))
}

export async function enqueueTurn(input: {
  agentSlug?: string
  project?: string
  workspace?: string
  prompt: string
  threadKey?: string
}): Promise<TurnOut> {
  const { agentSlug = '', project = '', workspace = '', prompt, threadKey = '' } = input
  const target = agentSlug || project
  // A stable-enough idempotency key: a double-tap of Send within the same second
  // collapses server-side rather than firing twice.
  const key = `cmd-${target}-${Date.now()}`
  const body = {
    agent_slug: agentSlug,
    project,
    origin: 'api',
    idempotency_key: key,
    prompt,
    // A thread_key makes the runner REUSE one session across dispatches (the
    // phone owns a persistent thread per target) rather than forking a fresh
    // emdash task each time. The runner reads origin_ref.thread_key.
    origin_ref: threadKey ? { thread_key: threadKey } : {},
    routing: 'prefer_local',
    // `satisfies` keeps the origin/routing string literals narrow so they match the
    // generated enum unions (origin: board|api|…; routing: prefer_local|…) instead
    // of widening to `string`, and flags any future TurnIn schema drift here.
  } satisfies components['schemas']['TurnIn']
  // A repo turn must land in its owning workspace; pin it explicitly.
  const init = project
    ? { body, headers: { [WORKSPACE_HEADER]: workspace } }
    : { body }
  const res = await apiV2.POST('/api/harness/turns/', init)
  return unwrap(res, 'enqueueTurn')
}

// Poll a turn's lifecycle — the Continue flow watches queued -> running (i.e. the
// runner has claimed it and is delivering the prompt into the live session).
export async function getTurn(turnId: string): Promise<TurnOut> {
  const res = await apiV2.GET('/api/harness/turns/{turn_id}', {
    params: { path: { turn_id: turnId } },
  })
  return unwrap(res, 'getTurn')
}

// Un-queue a misfired turn (queued only; the server 409s a running turn).
export async function cancelTurn(turnId: string): Promise<TurnOut> {
  const res = await apiV2.POST('/api/harness/turns/{turn_id}/cancel', {
    params: { path: { turn_id: turnId } },
  })
  return unwrap(res, 'cancelTurn')
}

// Who may ADMINISTER a box — the explicit grant that lets someone other than the
// owner set its credentials, sign it back in, and send work to it. Listing is
// open to anyone who already administers it; granting and revoking stay with the
// OWNER (a grantee minting grantees makes the list self-propagating).
export type RunnerAdmin = components['schemas']['RunnerAdminOut']

export async function listRunnerAdmins(runnerId: string): Promise<RunnerAdmin[]> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/admins', {
    params: { path: { runner_id: runnerId } },
  })
  return Array.from(unwrap(res, 'listRunnerAdmins'))
}

export async function grantRunnerAdmin(runnerId: string, email: string): Promise<RunnerAdmin> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/admins', {
    params: { path: { runner_id: runnerId } },
    body: { email },
  })
  return unwrap(res, 'grantRunnerAdmin')
}

export async function revokeRunnerAdmin(runnerId: string, userId: number): Promise<void> {
  const res = await apiV2.DELETE('/api/harness/runners/{runner_id}/admins/{user_id}', {
    params: { path: { runner_id: runnerId, user_id: userId } },
  })
  ensureOk(res, 'revokeRunnerAdmin')
}

// Which workspaces a box SERVES. A runner takes a workspace's work only when it is
// enrolled there (or in a workspace above it — `covers` lists the divisions a row
// reaches) AND its owner is an editor or above there (`serving`). Pairing
// enrolls a box only where it paired; joining another workspace never enrolls your
// existing boxes. Owner or administrator; an administrator sees and names only the
// workspaces they are a member of themselves.
export type RunnerEnrollment = components['schemas']['RunnerEnrollmentOut']

export async function listRunnerWorkspaces(runnerId: string): Promise<RunnerEnrollment[]> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/workspaces', {
    params: { path: { runner_id: runnerId } },
  })
  // `covers` is an array, so the row hits the Readable<T> degradation (see toRunner).
  return Array.from(unwrap(res, 'listRunnerWorkspaces')) as unknown as RunnerEnrollment[]
}

export async function enrollRunnerWorkspace(runnerId: string, workspace: string): Promise<RunnerEnrollment> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/workspaces', {
    params: { path: { runner_id: runnerId } },
    body: { workspace },
  })
  return unwrap(res, 'enrollRunnerWorkspace') as unknown as RunnerEnrollment
}

export async function unenrollRunnerWorkspace(runnerId: string, workspace: string): Promise<void> {
  const res = await apiV2.DELETE('/api/harness/runners/{runner_id}/workspaces/{workspace}', {
    params: { path: { runner_id: runnerId, workspace } },
  })
  ensureOk(res, 'unenrollRunnerWorkspace')
}

// Whether a box takes SESSION work — Slack threads and web chat. Without it a runner
// never appears in "start a session" and a Slack turn routed only to it reads as
// unrouted. Owner-only (PATCH resolves through _runner_or_404). `projects` and
// `profiles` are REPORTED by the box on every heartbeat, so they are left out of
// the write rather than echoed back stale.
export async function setRunnerSessions(runner: RunnerOut, sessions: boolean): Promise<RunnerOut> {
  const declared = { ...((runner.capabilities ?? {}) as Record<string, unknown>) }
  delete declared.projects
  delete declared.profiles
  const res = await apiV2.PATCH('/api/harness/runners/{runner_id}', {
    params: { path: { runner_id: runner.id } },
    body: { capabilities: { ...declared, sessions } },
  })
  return toRunner(unwrap(res, 'setRunnerSessions'))
}

// Declare what a box's owner vouches for (`sensitive_data`). Human-only, and only its owner or a runner admin;
// an unknown flag is a 422 that names it.
export async function setRunnerFlags(runnerId: string, flags: string[]): Promise<RunnerOut> {
  const res = await apiV2.PUT('/api/harness/runners/{runner_id}/flags', {
    params: { path: { runner_id: runnerId } },
    body: { flags },
  })
  return toRunner(unwrap(res, 'setRunnerFlags'))
}

// The fleet hold (apps/harness/models.py::FleetHold): while held, NO runner claims
// anything; turns wait queued. Readable by anyone; held by a superuser or a named
// holder (Ada — `can_hold`), released by a superuser only (`can_release`).
export type FleetHoldOut = components['schemas']['FleetHoldOut']

export async function getFleetHold(): Promise<FleetHoldOut> {
  return unwrap(await apiV2.GET('/api/harness/fleet-hold'), 'getFleetHold')
}

export async function holdFleet(note = ''): Promise<FleetHoldOut> {
  return unwrap(await apiV2.POST('/api/harness/fleet-hold', { body: { note } }), 'holdFleet')
}

export type FleetStopOut = components['schemas']['FleetStopOut']

export async function stopFleet(): Promise<FleetStopOut> {
  return unwrap(await apiV2.POST('/api/harness/fleet-stop'), 'stopFleet')
}

export async function releaseFleetHold(): Promise<FleetHoldOut> {
  return unwrap(await apiV2.POST('/api/harness/fleet-hold/release'), 'releaseFleetHold')
}

// Site operators — the superusers who hold the fleet controls (apps/system/operators.py).
export type OperatorOut = components['schemas']['OperatorOut']

export type DowngradeReadinessOut = components['schemas']['DowngradeReadinessOut']
export type DowngradeReadinessRunnerOut = components['schemas']['DowngradeReadinessRunnerOut']

/** The downgrade guard's health across the fleet (superuser only). */
export async function getDowngradeReadiness(): Promise<DowngradeReadinessOut> {
  // Plain JSON with real arrays; Readable<T> types them ArrayLike (see toRunner above).
  return unwrap(await apiV2.GET('/api/crypto/downgrade-readiness'), 'getDowngradeReadiness') as unknown as DowngradeReadinessOut
}

export async function listOperators(): Promise<OperatorOut[]> {
  return Array.from(unwrap(await apiV2.GET('/api/system/operators'), 'listOperators'))
}

export async function addOperator(email: string): Promise<OperatorOut> {
  return unwrap(await apiV2.POST('/api/system/operators', { body: { email } }), 'addOperator')
}

export async function removeOperator(userId: number): Promise<void> {
  ensureOk(
    await apiV2.DELETE('/api/system/operators/{user_id}', { params: { path: { user_id: userId } } }),
    'removeOperator',
  )
}

// The workspace controls — the fleet's hold and stop, for one workspace's tree.
export type WorkspaceHoldOut = components['schemas']['WorkspaceHoldOut']

export async function getWorkspaceHold(slug: string): Promise<WorkspaceHoldOut> {
  return unwrap(
    await apiV2.GET('/api/harness/workspaces/{slug}/hold', { params: { path: { slug } } }),
    'getWorkspaceHold',
  )
}

export async function holdWorkspace(slug: string, note = ''): Promise<WorkspaceHoldOut> {
  return unwrap(
    await apiV2.POST('/api/harness/workspaces/{slug}/hold', { params: { path: { slug } }, body: { note } }),
    'holdWorkspace',
  )
}

export async function releaseWorkspaceHold(slug: string): Promise<WorkspaceHoldOut> {
  return unwrap(
    await apiV2.POST('/api/harness/workspaces/{slug}/hold/release', { params: { path: { slug } } }),
    'releaseWorkspaceHold',
  )
}

export async function stopWorkspace(slug: string): Promise<FleetStopOut> {
  return unwrap(
    await apiV2.POST('/api/harness/workspaces/{slug}/stop', { params: { path: { slug } } }),
    'stopWorkspace',
  )
}
