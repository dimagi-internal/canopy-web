import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { approveRunnerDeviceKey, revokeRunnerDeviceKey, type RunnerDeviceKeyOut } from '@/api/deviceKeys'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'
import { approveAndGrant, unlockVaultKey, vouchForMyMachine } from '@/vault/operations'
import { useGiveAccess } from '@/vault/useGiveAccess'
import { canOpenText, keyPlace, machineDescription } from './machineText'

// The machines that may open agents' secrets (Canopy Vault). Each holds a key made inside its own hardware; approving one (a
// passkey touch) hands it a copy of the key to the agents it runs. Shown as one
// plain line per machine — which machine, where its key lives, what it can
// open. Shared by the account Settings page and an agent's Credentials.

export function DeviceKeysTable({
  keys,
  onChange,
  highlight,
}: {
  keys: RunnerDeviceKeyOut[]
  onChange: (next: RunnerDeviceKeyOut) => void
  /** A key id to mark (the `approve_url` a box printed). */
  highlight?: string | null
}) {
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Zero-knowledge agents this key now waits on: offered
  // right after approving it, so the box can read them on its next turn.
  const [grant, setGrant] = useState<{ key: string; agents: string[]; done: string[] } | null>(null)
  const giver = useGiveAccess()
  const unlocker = { prompt: giver.prompt, element: giver.element }
  // Revoked keys are history: out of the way unless asked for (or linked to).
  const [showRevoked, setShowRevoked] = useState(false)
  const revoked = keys.filter((k) => k.status === 'revoked' && k.id !== highlight)
  const visible = showRevoked ? keys : keys.filter((k) => !revoked.includes(k))
  // A runner fleet's machines are one row: they are managed, and let in to agents, on the
  // fleet's page. A key of one that waits for a person's approval keeps its own row.
  const fleets = fleetGroups(visible)
  // What waits on you comes first, so the rows the callout names are the top ones.
  const own = visible.filter((k) => !inFleetRow(k))
  const shown = [...own.filter((k) => waitingOn(k)), ...own.filter((k) => !waitingOn(k))]
  const waitingFleets = fleets.filter((f) => fleetWaiting(f).length > 0)
  // Rows the callout pointed at: tinted until the next pointing.
  const [pointed, setPointed] = useState<string[]>([])
  const pointAt = (ids: string[]) => {
    setPointed(ids)
    document.querySelector(`[data-testid="${ids[0]}"]`)?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
  }
  // A link to one machine (a setup step's "Let … in", a box's approve_url) lands on
  // its row, not the top of a long Settings page.
  const marked = !!highlight && keys.some((k) => k.id === highlight)
  const markedFleet = fleets.find((f) => f.keys.some((k) => k.id === highlight))?.fleet.id
  useEffect(() => {
    if (!marked) return
    const testid = markedFleet ? `device-key-fleet-${markedFleet}` : `device-key-${highlight}`
    document.querySelector(`[data-testid="${testid}"]`)?.scrollIntoView?.({ block: 'center' })
  }, [marked, markedFleet, highlight])

  const grantAll = async (g0 = grant) => {
    if (!g0) return
    setGrant(g0)
    setBusy('grant')
    setError(null)
    try {
      await giver.run(g0.agents.filter((a) => !g0.done.includes(a)), {
        onDone: (slug) => setGrant((g) => (g ? { ...g, done: [...g.done, slug] } : g)),
      })
      const row = keys.find((k) => k.id === g0.key)
      if (row) onChange({ ...row, zk_pending_agents: [] })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not give this runner access')
    } finally {
      setBusy(null)
    }
  }

  // My own machine, for agents whose vault I am a member of but do not manage: one
  // passkey touch signs for it, and a keeper hands it the key within minutes.
  const vouch = async (k: RunnerDeviceKeyOut) => {
    setBusy(k.id)
    setError(null)
    try {
      const me = await unlockVaultKey(unlocker.prompt)
      const done = await vouchForMyMachine(k, k.zk_vouch_agents ?? [], me)
      onChange({ ...k, zk_vouch_agents: (k.zk_vouch_agents ?? []).filter((a) => !done.includes(a.slug)) })
      if (done.length < (k.zk_vouch_agents ?? []).length) setError('Could not confirm this machine for every agent')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not confirm this machine')
    } finally {
      setBusy(null)
    }
  }

  // A machine that already holds an agent's vault key, but that nobody signed for: a
  // credential a person delegated (their GitHub token) waits on that signature. Any
  // manager of the agent's vault may sign, whoever owns the runner.
  const sign = async (k: RunnerDeviceKeyOut) => {
    const agents = k.zk_sign_agents ?? []
    setBusy(k.id)
    setError(null)
    try {
      const me = await unlockVaultKey(unlocker.prompt)
      const done = await vouchForMyMachine(k, agents, me)
      onChange({ ...k, zk_sign_agents: agents.filter((a) => !done.includes(a.slug)) })
      if (done.length < agents.length) setError('Could not give this machine access')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not give this machine access')
    } finally {
      setBusy(null)
    }
  }

  const act = async (id: string, fn: (id: string) => Promise<RunnerDeviceKeyOut>) => {
    setBusy(id)
    setError(null)
    try {
      const next = await fn(id)
      onChange(next)
      if (next.zk_pending_agents?.length) setGrant({ key: id, agents: [...next.zk_pending_agents], done: [] })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed')
    } finally {
      setBusy(null)
    }
  }

  // Approve = wrap: a key that zero-knowledge agents will
  // wait on is approved and handed their vault keys in ONE passkey touch.
  const approve = async (k: RunnerDeviceKeyOut) => {
    const agents = k.zk_pending_agents ?? []
    const mine = k.zk_vouch_agents ?? []
    if (!agents.length && !mine.length) return act(k.id, approveRunnerDeviceKey)
    setBusy(k.id)
    setError(null)
    try {
      const out = await approveAndGrant(k.id, [...agents], unlocker.prompt, [...mine])
      onChange(out.key)
      if (out.failed.length) setGrant({ key: k.id, agents: [...out.granted, ...out.failed], done: out.granted })
      else if (out.granted.length) setGrant({ key: k.id, agents: out.granted, done: out.granted })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed')
    } finally {
      setBusy(null)
    }
  }

  if (keys.length === 0) {
    return (
      <p className="text-[12px] text-muted-foreground" data-testid="device-keys-empty">
        No runners yet.
      </p>
    )
  }

  const waitingRows = shown.filter((k) => waitingOn(k))
  // The callout's button for a row runs that row's own handler: one action, two places to press it.
  const run = (k: RunnerDeviceKeyOut, w: Waiting) => {
    if (w === 'give') return void grantAll({ key: k.id, agents: [...(k.zk_pending_agents ?? [])], done: [] })
    if (w === 'confirm') return void vouch(k)
    if (w === 'sign') return void sign(k)
    return void approve(k)
  }
  const rowsInOrder = [
    ...waitingRows.map((k) => ({ key: k })),
    ...fleets.map((f) => ({ fleet: f })),
    ...shown.filter((k) => !waitingOn(k)).map((k) => ({ key: k })),
  ]

  return (
    <>
      <WaitingCallout
        rows={waitingRows}
        fleets={waitingFleets}
        busy={busy !== null}
        onRun={run}
        onPoint={pointAt}
      />
      <ul className="divide-y divide-border" data-testid="device-keys">
        {rowsInOrder.map((r) => {
          if ('fleet' in r) {
            const f = r.fleet
            return <FleetRow key={f.fleet.id} group={f}
                             marked={f.fleet.id === markedFleet || pointed.includes(`device-key-fleet-${f.fleet.id}`)} />
          }
          const k = r.key
          const opens = canOpenText(k)
          const tint = pointed.includes(`device-key-${k.id}`)
            ? 'rounded-md bg-warning/10 px-2 ring-1 ring-warning/40'
            : highlight === k.id ? 'rounded-md bg-primary/5 px-2' : ''
          return (
            <li
              key={k.id}
              data-testid={`device-key-${k.id}`}
              data-pointed={pointed.includes(`device-key-${k.id}`) ? 'true' : undefined}
              className={`flex flex-col gap-2 py-2 sm:flex-row sm:items-center sm:justify-between ${tint}`}
            >
              <div className="min-w-0 space-y-0.5">
                {/* One line per machine: which one it is, where its key lives,
                    what it can open. The key's id (an EC2 instance role, or a
                    thumbprint) tells one key from another on hover; nobody reads it. */}
                <p className="text-[13px] text-foreground" title={k.kind === 'aws-iam' && k.role_arn ? k.role_arn : k.jkt}
                   data-testid={`device-key-line-${k.id}`}>
                  <span className="font-medium">{k.runner_name}</span>
                  <span className="text-muted-foreground">
                    {' — '}{machineDescription(k)} · {keyPlace(k)}{opens ? ` · ${opens}` : ''}
                  </span>
                </p>
                <p className="text-[12px]" data-testid={`device-key-status-${k.id}`}>
                  {k.status === 'pending' ? (
                    <span className="text-warning">
                      Waiting for your approval — approving gives it a copy of the key to your agents&rsquo; secrets
                    </span>
                  ) : k.status === 'revoked' ? (
                    <span className="text-muted-foreground">Revoked — it can no longer open anything</span>
                  ) : k.ecdh_waiting ? (
                    // Still online and running other agents; it just cannot open
                    // private secrets until its new key is approved.
                    <span className="text-warning" data-testid={`device-key-ecdh-waiting-${k.id}`}>
                      New key waiting — approve to give it access
                    </span>
                  ) : k.rsa_waiting ? (
                    // The same approved machine, adding an RSA-4096 key beside its key: it keeps
                    // reading what it reads now; approving lets new secrets be sealed to the RSA key.
                    <span className="text-warning" data-testid={`device-key-rsa-waiting-${k.id}`}>
                      Adding an RSA key — the same machine; approve to use it
                    </span>
                  ) : (
                    <span className="text-muted-foreground">
                      Approved{k.approved_by_email ? ` by ${k.approved_by_email}` : ''}
                      {k.last_used_at ? ` · last used ${relativeAge(k.last_used_at)}` : ''}
                    </span>
                  )}
                </p>
              </div>
              <div className="flex shrink-0 flex-wrap gap-2">
                {/* An approved machine that agents still wait on (approved
                    before they existed, or by someone else): one touch lets it in. */}
                {k.can_manage && k.status === 'active' && !k.ecdh_waiting && (k.zk_pending_agents ?? []).length > 0 && (
                  <button
                    type="button"
                    data-testid={`device-key-give-${k.id}`}
                    onClick={() => void grantAll({ key: k.id, agents: [...(k.zk_pending_agents ?? [])], done: [] })}
                    disabled={busy !== null}
                    className="min-h-11 rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0"
                  >
                    Give access
                  </button>
                )}
                {/* My own approved machine that an agent whose vault I am only a
                    member of still waits on: I sign for it, a keeper grants it. */}
                {k.can_manage && k.status === 'active' && !k.ecdh_waiting && (k.zk_vouch_agents ?? []).length > 0 && (
                  <button
                    type="button"
                    data-testid={`device-key-vouch-${k.id}`}
                    onClick={() => void vouch(k)}
                    disabled={busy !== null}
                    className="min-h-11 rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0"
                  >
                    Confirm access
                  </button>
                )}
                {k.status === 'active' && !k.ecdh_waiting && (k.zk_sign_agents ?? []).length > 0 && (
                  <button
                    type="button"
                    data-testid={`device-key-sign-${k.id}`}
                    title="This machine holds the agent's vault but nobody you trust signed for it: until someone does, lent credentials and the agent's AWS keys do not reach it"
                    onClick={() => void sign(k)}
                    disabled={busy !== null}
                    className="min-h-11 rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0"
                  >
                    Give access
                  </button>
                )}
                {k.can_manage && (k.status === 'pending' || k.ecdh_waiting || k.rsa_waiting) && (
                  <button
                    type="button"
                    data-testid={`device-key-approve-${k.id}`}
                    onClick={() => void approve(k)}
                    disabled={busy !== null}
                    className="min-h-11 rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0"
                  >
                    Approve
                  </button>
                )}
                {/* A fleet's machines are managed on the fleet's page, never one key at a time. */}
                {k.can_manage && k.status !== 'revoked' && !k.fleet && (
                  <button
                    type="button"
                    onClick={() => {
                      if (window.confirm(`Revoke ${k.runner_name}? It stops being able to open your agents’ secrets immediately.`)) {
                        void act(k.id, revokeRunnerDeviceKey)
                      }
                    }}
                    disabled={busy !== null}
                    className="min-h-11 rounded-md border border-input px-3 py-1 text-[12px] text-foreground hover:border-destructive hover:text-destructive disabled:opacity-40 sm:min-h-0"
                  >
                    Revoke
                  </button>
                )}
              </div>
            </li>
          )
        })}
      </ul>
      {revoked.length > 0 && (
        <button type="button" className="mt-1 text-[12px] text-primary hover:underline" data-testid="device-keys-show-revoked"
                onClick={() => setShowRevoked((v) => !v)}>
          {showRevoked ? 'Hide revoked' : `Show revoked (${revoked.length})`}
        </button>
      )}
      {grant && (
        <div className="mt-2 flex flex-wrap items-center gap-2 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-[12px]"
             data-testid="device-key-zk-grant">
          <span className="text-foreground">
            {grant.done.length === grant.agents.length
              ? `Done: this runner can now open ${grant.agents.join(', ')}.`
              : `This runner is waiting to open ${grant.agents.join(', ')}.`}
          </span>
          {grant.done.length < grant.agents.length && (
            <button type="button" onClick={() => void grantAll()} disabled={busy !== null}
                    data-testid="device-key-zk-grant-button"
                    className="min-h-11 rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0">
              Give it access
            </button>
          )}
          <button type="button" onClick={() => setGrant(null)} className="text-muted-foreground hover:text-foreground">
            Dismiss
          </button>
          {unlocker.element}
        </div>
      )}
      {!grant && unlocker.element}
      {error && (
        <p className="mt-2 text-[12px] text-destructive" data-testid="device-keys-error">
          {error}
        </p>
      )}
    </>
  )
}

type FleetOfKey = NonNullable<RunnerDeviceKeyOut['fleet']>

interface FleetGroup {
  fleet: FleetOfKey
  keys: RunnerDeviceKeyOut[]
}

/** A key shown inside its fleet's one row: a fleet member's, with nothing of its own to
 *  approve or sign for (a machine waiting on its person's Confirm access keeps its row). */
function inFleetRow(k: RunnerDeviceKeyOut): boolean {
  return !!k.fleet && k.status === 'active' && !k.ecdh_waiting && !k.rsa_waiting
    && !(k.zk_vouch_agents ?? []).length && !(k.zk_sign_agents ?? []).length
}

/** The fleets among `keys`, each with its members' keys, in the order first seen. */
function fleetGroups(keys: readonly RunnerDeviceKeyOut[]): FleetGroup[] {
  const out = new Map<string, FleetGroup>()
  for (const k of keys) {
    if (!inFleetRow(k)) continue
    const f = k.fleet as FleetOfKey
    const g = out.get(f.id) ?? { fleet: f, keys: [] }
    g.keys.push(k)
    out.set(f.id, g)
  }
  return [...out.values()]
}

/** What a machine waits on you for, if anything: the same conditions as its row's buttons.
 *  An approval (a new machine, a new key, an RSA key beside its key) comes before giving access. */
export type Waiting = 'new-machine' | 'new-key' | 'rsa-key' | 'give' | 'confirm' | 'sign'

export function waitingOn(k: RunnerDeviceKeyOut): Waiting | null {
  if (k.can_manage && k.status === 'pending') return 'new-machine'
  if (k.can_manage && k.ecdh_waiting) return 'new-key'
  if (k.can_manage && k.rsa_waiting) return 'rsa-key'
  if (k.status !== 'active' || k.ecdh_waiting) return null
  if (k.can_manage && (k.zk_pending_agents ?? []).length > 0) return 'give'
  if (k.can_manage && (k.zk_vouch_agents ?? []).length > 0) return 'confirm'
  if ((k.zk_sign_agents ?? []).length > 0) return 'sign'
  return null
}

const APPROVAL: ReadonlySet<Waiting> = new Set(['new-machine', 'new-key', 'rsa-key'])

/** The agents a fleet's machines wait on, sorted. */
function fleetWaiting(g: FleetGroup): string[] {
  return [...new Set(g.keys.flatMap((k) => k.zk_pending_agents ?? []))].sort()
}

/** How many rows of the table wait on you: its own machines, and fleets agents wait on. */
export function runnersWaiting(keys: readonly RunnerDeviceKeyOut[]): number {
  const live = keys.filter((k) => k.status !== 'revoked')
  return live.filter((k) => !inFleetRow(k) && waitingOn(k)).length
    + fleetGroups(live).filter((g) => fleetWaiting(g).length > 0).length
}

function reason(k: RunnerDeviceKeyOut, w: Waiting): string {
  const agents = (xs: readonly { slug: string }[] | undefined) => (xs ?? []).map((a) => a.slug).join(', ')
  switch (w) {
    case 'new-machine': return 'New machine — approving gives it a copy of the key to your agents’ secrets'
    case 'new-key': return 'New key on a machine already approved — it keeps running, but opens no private secrets until you approve'
    case 'rsa-key': return 'Adding an RSA key — the same machine, a stronger key; it keeps reading what it reads now'
    case 'give': return `Approved, but ${(k.zk_pending_agents ?? []).join(', ')} still wait — give it access`
    case 'confirm': return `Your machine — confirm it for ${agents(k.zk_vouch_agents)}`
    case 'sign': return `Holds ${agents(k.zk_sign_agents)}’s vault, but nobody signed for it — give it access`
  }
}

const ACTION: Record<Waiting, string> = {
  'new-machine': 'Approve', 'new-key': 'Approve', 'rsa-key': 'Approve',
  give: 'Give access', confirm: 'Confirm access', sign: 'Give access',
}

/** The top of the list: what waits on you and why, each with its row's action, or a quiet
 *  line saying nothing does, so you know when you are done. */
function WaitingCallout({ rows, fleets, busy, onRun, onPoint }: {
  rows: RunnerDeviceKeyOut[]
  fleets: FleetGroup[]
  busy: boolean
  onRun: (k: RunnerDeviceKeyOut, w: Waiting) => void
  onPoint: (testids: string[]) => void
}) {
  const n = rows.length + fleets.length
  if (n === 0) {
    return (
      <p className="mb-1 text-[12px] text-muted-foreground" data-testid="device-keys-nothing-waiting">
        Nothing waiting for your approval.
      </p>
    )
  }
  const names = [...rows.map((k) => k.runner_name), ...fleets.map((f) => f.fleet.name)]
  const approvals = rows.filter((k) => APPROVAL.has(waitingOn(k) as Waiting)).length
  const head = approvals === n
    ? `${plural(n, 'machine')} ${n === 1 ? 'needs' : 'need'} your approval`
    : `${plural(n, 'runner')} ${n === 1 ? 'waits' : 'wait'} on you`
  const all = [...rows.map((k) => `device-key-${k.id}`), ...fleets.map((f) => `device-key-fleet-${f.fleet.id}`)]
  return (
    <div className="mb-2 space-y-2 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-[12px]"
         role="status" data-testid="device-keys-waiting">
      <p className="text-[13px] text-foreground">
        <span className="font-medium" data-testid="device-keys-waiting-head">{head}: {names.join(', ')}</span>
        {' '}
        <button type="button" onClick={() => onPoint(all)} data-testid="device-keys-waiting-show"
                className="min-h-11 text-primary hover:underline sm:min-h-0">
          Show {n === 1 ? 'it' : 'them'}
        </button>
      </p>
      <ul className="space-y-1">
        {rows.map((k) => {
          const w = waitingOn(k) as Waiting
          return (
            <li key={k.id} className="flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between"
                data-testid={`device-keys-waiting-${k.id}`}>
              <span className="min-w-0">
                <button type="button" onClick={() => onPoint([`device-key-${k.id}`])}
                        className="font-medium text-foreground hover:underline">{k.runner_name}</button>
                <span className="text-warning">{' — '}{reason(k, w)}</span>
              </span>
              <button type="button" onClick={() => onRun(k, w)} disabled={busy}
                      aria-label={`${ACTION[w]}: ${k.runner_name}`}
                      data-testid={`device-keys-waiting-act-${k.id}`}
                      className="min-h-11 shrink-0 self-start rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground disabled:opacity-40 sm:min-h-0 sm:self-auto">
                {ACTION[w]}
              </button>
            </li>
          )
        })}
        {fleets.map((f) => {
          const waits = fleetWaiting(f)
          return (
            <li key={f.fleet.id} className="flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between"
                data-testid={`device-keys-waiting-fleet-${f.fleet.id}`}>
              <span className="min-w-0">
                <button type="button" onClick={() => onPoint([`device-key-fleet-${f.fleet.id}`])}
                        className="font-medium text-foreground hover:underline">{f.fleet.name}</button>
                <span className="text-warning">{' — '}{waits.join(', ')} {waits.length === 1 ? 'waits' : 'wait'} on this fleet</span>
              </span>
              <Link to={`${scopedPath(f.fleet.workspace, `/settings/topology/fleets/${f.fleet.id}`)}#agents`}
                    className="inline-flex min-h-11 shrink-0 items-center self-start rounded-md bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground sm:min-h-0 sm:self-auto">
                Open the fleet
              </Link>
            </li>
          )
        })}
      </ul>
    </div>
  )
}

function plural(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? '' : 's'}`
}

/** One row for a whole fleet: how many machines, and whether agents wait on it. Its link is
 *  the fleet's page, where one approval lets every machine open an agent's secrets. */
function FleetRow({ group, marked }: { group: FleetGroup; marked: boolean }) {
  const { fleet, keys } = group
  const waiting = fleetWaiting(group)
  const opens = [...new Map(keys.flatMap((k) => k.can_open ?? []).map((a) => [a.slug, a.name || a.slug])).values()]
  const page = scopedPath(fleet.workspace, `/settings/topology/fleets/${fleet.id}`)
  const machines = `${plural(fleet.machines ?? 0, 'machine')}${fleet.standby ? ` (${fleet.standby} standby)` : ''}`
  return (
    <li data-testid={`device-key-fleet-${fleet.id}`}
        className={`flex flex-col gap-2 py-2 sm:flex-row sm:items-center sm:justify-between ${marked ? 'rounded-md bg-primary/5 px-2' : ''}`}>
      <div className="min-w-0 space-y-0.5">
        <p className="text-[13px] text-foreground">
          <Link to={page} className="font-medium text-primary hover:underline">{fleet.name}</Link>
          <span className="text-muted-foreground">
            {' · '}cloud fleet · {machines}{opens.length ? ` · can open ${opens.join(', ')}` : ''}
          </span>
        </p>
        <p className="text-[12px]" data-testid={`device-key-fleet-status-${fleet.id}`}>
          {waiting.length > 0 ? (
            <Link to={`${page}#agents`} className="text-warning underline">
              {waiting.length === 1 ? '1 agent' : `${waiting.length} agents`} waiting — open the fleet to give access
            </Link>
          ) : (
            <span className="text-muted-foreground">Its machines are managed on the fleet&rsquo;s page</span>
          )}
        </p>
      </div>
    </li>
  )
}
