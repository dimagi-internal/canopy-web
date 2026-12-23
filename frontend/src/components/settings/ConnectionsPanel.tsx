import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  connectionStartPath,
  disconnectMine,
  endTemporaryAccess,
  listMyConnections,
  setGrantTools,
  turnOffServerUse,
  type ConnectionOut,
  type ConnectionsView,
  type DisconnectOut,
  type ProviderOut,
  type TemporaryAccessOut,
  type TemporaryEndedOut,
} from '@/api/connections'
import { Badge, Button } from 'canopy-ui/ui'
import { scopedPath } from '@/lib/scopedLinks'
import { agentCantUse } from '@/connections/reachWords'
import { NeedsUpdate } from './NeedsUpdate'
import { presetOf, presetsFor, TOOLS_LIMIT } from '@/connections/toolPresets'

/**
 * Connect the services canopy acts on for you: one section per provider the API
 * lists (`providers`), nothing hard-coded here. Same shape as the GitHub panel: a
 * per-user grant, sealed to its owner, started by a full-page navigation to the
 * provider and reported back through the query string.
 *
 * A provider is set up per WORKSPACE (its admin registers the OAuth app), so the
 * API lists one provider row per (workspace, provider). They render as one
 * section per provider with a Connect button per workspace; the workspace is
 * named only where leaving it out would be ambiguous.
 */
export function ConnectionsPanel() {
  const [data, setData] = useState<ConnectionsView | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const { pathname } = useLocation()
  const [params, setParams] = useSearchParams()
  const outcome = params.get('connection') ? params : null

  const load = useCallback(() => {
    listMyConnections().then((d) => { setData(d); setError('') }).catch(() => setError('Could not read your connectors.'))
  }, [])
  useEffect(load, [load, outcome?.get('status')])

  function dismiss() {
    const next = new URLSearchParams(params)
    for (const k of ['connection', 'status', 'reason']) next.delete(k)
    setParams(next, { replace: true })
  }

  async function disconnect(c: ConnectionOut) {
    setBusy(c.id)
    setError('')
    setNotice('')
    try {
      setNotice(disconnected(await disconnectMine(c.id), c.owner_key_replaced))
      load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not disconnect.')
    } finally {
      setBusy(null)
    }
  }

  async function endAccess(t: TemporaryAccessOut, title: string) {
    setBusy(t.id)
    setError('')
    setNotice('')
    try {
      setNotice(ended(await endTemporaryAccess(t.id), title))
      load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not end it.')
    } finally {
      setBusy(null)
    }
  }

  if (data === null) return error ? <p className="text-[13px] text-destructive">{error}</p> : null

  return (
    <div className="rounded-xl border border-border bg-card p-5 space-y-4" data-testid="connections-panel">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Connectors</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          Accounts you sign in to here are sealed to your vault key, so canopy cannot read them
          {data.connections.some((c) => c.server_use) ? ', except any with Project screens on.' : '.'} You choose which
          of your agents and enrolled computers may use each one.
        </p>
      </div>
      <ConnectOutcome params={outcome} onDismiss={dismiss} knownProviders={data.providers} />
      {error && <p className="text-[13px] text-destructive">{error}</p>}
      {notice && <p role="status" className="text-[13px] text-success">{notice}</p>}
      <AllowedForAWhile
        rows={data.temporary ?? []}
        providers={data.providers}
        busy={busy}
        onEnd={endAccess}
      />
      {groupByProvider(data.providers).map((rows) => (
        <ProviderSection
          key={rows[0].name}
          rows={rows}
          connections={listed(data.connections).filter((c) => c.provider === rows[0].name)}
          nameWorkspaces={new Set(listed(data.connections).map((c) => c.workspace ?? '')).size > 1}
          startPath={(ws) => connectionStartPath(rows[0].name, ws, pathname)}
          returnTo={pathname}
          busy={busy}
          onDisconnect={disconnect}
          onChanged={load}
        />
      ))}
    </div>
  )
}

/** What a disconnect did, and who is left to end the sign-in at the provider: canopy-web already
 *  did (`revoked`), a machine that holds it, or canopy-web's own retries. */
export function disconnected({ outcome, machine_revokes }: DisconnectOut, keyReplaced = false): string {
  if (outcome === 'revoked') return 'Disconnected. The sign-in has been ended at Salesforce or Google.'
  if (outcome === 'revoking') {
    return machine_revokes
      ? 'Disconnected. A machine will revoke it shortly.'
      : 'Disconnected. canopy will keep trying to end this sign-in.'
  }
  const idles = 'Disconnected. Salesforce or Google may keep the old sign-in alive until it idles out.'
  // Nothing else kills that token now, and the old key can still read it.
  return keyReplaced ? `${idles} Revoke it at Salesforce or Google yourself.` : idles
}

/** What ending access that was allowed for a while did. */
export function ended({ outcome }: TemporaryEndedOut, title: string): string {
  return outcome === 'revoked'
    ? `Ended. ${title} has been told, and canopy no longer holds it.`
    : `Ended. canopy no longer holds it; ${title} could not be reached, so its sign-in runs out by itself.`
}

/** "Thursday, 5 December, 14:30" in the viewer's own time. */
function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { weekday: 'long', day: 'numeric', month: 'long', hour: 'numeric', minute: '2-digit' })
}

/**
 * Access that ends by itself (`temporary`): an account allowed for a while for one app (`for_app`,
 * named by its title) or for your pages in a workspace that are in no app, or lent to an agent for
 * turns you start. Each says when it ends, with a button to end it now (no passkey: ending only takes
 * access away).
 */
export function AllowedForAWhile({
  rows,
  providers,
  busy,
  onEnd,
}: {
  rows: readonly TemporaryAccessOut[]
  providers: readonly ProviderOut[]
  busy: string | null
  onEnd: (t: TemporaryAccessOut, title: string) => void
}) {
  if (rows.length === 0) return null
  const titleOf = (name: string) => providers.find((p) => p.name === name)?.title ?? name
  return (
    <section className="space-y-2" data-testid="allowed-for-a-while">
      <h3 className="text-[13px] font-semibold text-foreground">Allowed for a while</h3>
      <ul className="space-y-2">
        {rows.map((t) => {
          const title = titleOf(t.provider)
          const forWhat = t.agent
            ? `Lent to ${t.agent} for runs you start, in ${t.workspace}`
            : t.for_app
              ? `For the ${t.for_app_title ?? t.for_app} app, in ${t.workspace}`
              : `For your pages in ${t.workspace} that are not part of an app`
          return (
            <li key={t.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-border p-3">
              <div className="min-w-0 space-y-0.5">
                <p className="text-sm text-foreground">
                  {title}{t.account_label ? ` (${t.account_label})` : ''}
                </p>
                <p className="text-[12px] text-muted-foreground">{forWhat}. Ends {when(t.expires_at)}.</p>
              </div>
              <Button variant="outline" size="sm" disabled={busy === t.id} onClick={() => onEnd(t, title)}>
                {busy === t.id ? 'Ending…' : 'End now'}
              </Button>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

const KEY_REPLACED = 'Sealed to a vault key you replaced. New tokens stay readable by the old key until you '
  + 'disconnect and connect again. If it may have leaked, disconnect now.'
const THEIR_KEY_REPLACED = 'Sealed to a vault key the person who connected it replaced. New tokens stay readable by '
  + 'the old key until it is disconnected and connected again. If that key may have leaked, disconnect now.'

/** What a callback `reason` code says, as a fixed sentence (never the query text). */
const REASONS: Record<string, string> = {
  not_configured: 'is not set up for this workspace.',
  access_denied: 'was not approved on the provider’s consent screen.',
  bad_state: 'took too long or was started elsewhere. Try again.',
  // Also what someone sees after leaving the workspace, or for an agent that moved:
  // not only a missing admin role.
  forbidden: 'is no longer allowed for this account or workspace.',
  insufficient_scope: 'was connected without every permission canopy needs. Connect again and allow them all.',
  no_vault_key: 'needs your vault key first. Set up your vault key in Settings, then connect again.',
  revoking: 'is being disconnected. Wait for that to finish, then connect again.',
  bad_duration: 'can be allowed for 5 minutes up to 30 days. Choose again.',
  temporary_unsupported: 'can’t be allowed that way.',
  bad_app: 'can’t be allowed for that app: it is not one you can open in this workspace.',
  wrong_account:
    'was signed in with an account this connection may not use — sign in as the agent’s own account, or one in the workspace’s allowed domains.',
}

/** Reasons that are a whole sentence, not a continuation of the provider's name. */
const WHOLE_REASONS: Record<string, string> = {
  owner_changed: 'This account is connected with a vault key that is not yours now. Disconnect it first, then connect again.',
  provider_error: 'Salesforce or Google refused this sign-in. Check the app’s settings, then try again.',
}

/** The `?connection=…&status=…&reason=…` result banner, shared with the agent panel.
 *  The query string is attacker-controllable, so nothing from it is shown
 *  verbatim: the provider only if it is a known one, the reason only as a fixed string. */
export function ConnectOutcome({
  params,
  onDismiss,
  knownProviders,
}: {
  params: URLSearchParams | null
  onDismiss: () => void
  knownProviders: readonly { name: string; title: string }[]
}) {
  const key = params?.get('connection')
  if (!params || !key) return null
  const known = knownProviders.find((p) => p.name === key)
  const who = known ? known.title : 'The connection'
  // `ok`: allowed for a while (a grant that ends by itself); `connected`: a stored connection.
  const allowed = params.get('status') === 'ok'
  const ok = params.get('status') === 'connected' || allowed
  const reason = REASONS[params.get('reason') ?? '']
  const whole = WHOLE_REASONS[params.get('reason') ?? '']
  const text = allowed
    ? `${who} allowed. It is listed under Allowed for a while, with when it ends.`
    : ok
    ? `${who} connected.`
    : whole
      ? whole
      : reason
      ? `${who} ${reason}`
      : `Connecting ${known ? known.title : 'the service'} failed. Try again.`
  return (
    <div
      role="status"
      className={`flex items-start justify-between gap-3 rounded border p-3 text-[13px] ${
        ok ? 'border-success/30 bg-success/10 text-success' : 'border-destructive/30 bg-destructive/10 text-destructive'
      }`}
    >
      <p>{text}</p>
      <button type="button" aria-label="Dismiss" onClick={onDismiss} className="shrink-0 opacity-70 hover:opacity-100">
        ×
      </button>
    </div>
  )
}

export function ConnectLink({ label, href }: { label: string; href: string }) {
  return (
    <a
      href={href}
      className="inline-flex items-center rounded bg-primary px-3 py-1.5 text-[13px] font-medium text-primary-foreground hover:bg-primary/90"
    >
      {label}
    </a>
  )
}

/** Scopes the app now asks for that this grant lacks (an admin added one after it
 *  was connected), as the words for what each allows; "" when none are missing. */
export function missingScopes(c: ConnectionOut): string {
  return (c.missing_scopes ?? []).map((s) => s.label || s.scope).join(', ')
}

/** One line of an account's summary: a short label, then the answer. */
export function Fact({ label, children, testId }: { label: string; children: ReactNode; testId?: string }) {
  return (
    <div data-testid={testId} className="grid gap-x-3 text-[12px] sm:grid-cols-[7rem_1fr]">
      <span className="text-muted-foreground">{label}</span>
      <div className="min-w-0 space-y-1 text-foreground">{children}</div>
    </div>
  )
}

/** What the account reaches, in words; the provider's own scope names are under Details. */
export function Reach({ c }: { c: ConnectionOut }) {
  const reaches = c.reaches ?? []
  return reaches.length === 0 ? null : <Fact label="Can reach">{reaches.join(', ')}</Fact>
}

export function lastUsed(c: ConnectionOut): string {
  if (!c.last_used_at) return 'Not used yet'
  const at = new Date(c.last_used_at)
  return `Last used ${at.toDateString() === new Date().toDateString() ? 'today' : at.toLocaleDateString()}`
}

/** The connection's own page, where lending, taking off, "use on my computers" and re-sharing all happen
 *  (`pages/connections/ConnectionPage.tsx`). */
export function sharePath(c: ConnectionOut, returnTo: string): string {
  return `${scopedPath(c.workspace, `/connections/${c.id}`)}?${new URLSearchParams({ return_to: returnTo })}`
}

/** A revoking connection is never listed (the server hides it; this is the second line). */
export function listed(cs: readonly ConnectionOut[]): ConnectionOut[] {
  return cs.filter((c) => c.state !== 'revoking')
}

const shareLink = 'text-primary hover:underline'

const CLASSICAL = 'Classical (P-256)'
const CLASSICAL_WHY = 'Shared with classical P-256 keys. Sharing it again moves it to RSA-4096 once everything it '
  + 'reaches can read that.'
const UPGRADE_WHY = 'Everything it reaches can now read RSA-4096: share it again, with the same choices, to move it there.'

/** A connection still shared with classical keys (connections v1): said beside its name. */
export function ClassicalBadge({ c }: { c: ConnectionOut }) {
  if (c.statement_v !== 1) return null
  return (
    <Badge variant="outline" className="ml-2 font-normal text-muted-foreground" title={CLASSICAL_WHY} data-testid="classical-badge">
      {CLASSICAL}
    </Badge>
  )
}

/** Set on an agent's own connection: connecting it means this agent has it, so there is nothing
 *  to share with it and it is never listed as lent to itself. */
type OwnerAgent = { slug: string; name?: string }

/**
 * What a connection of the viewer's (or an agent's own) is shared as, in plain words, and the
 * links to the connection's page. Everything here is read from the list view; nothing signs. Machines
 * that are not recipients (nobody the owner listed vouched for them, or a listed endorser left)
 * are not in this view, so the connection's page explains them and this links to it.
 */
export function SharingStatus(props: { c: ConnectionOut; returnTo: string; canChange?: boolean; onChanged?: () => void; owner?: OwnerAgent; screens?: ReactNode }) {
  const { c, canChange = true } = props
  return (
    <>
      {c.owner_key_replaced && (
        <p role="alert" className="text-[12px] text-warning">{canChange ? KEY_REPLACED : THEIR_KEY_REPLACED}</p>
      )}
      <Sharing {...props} />
    </>
  )
}

function Sharing({ c, returnTo, canChange = true, onChanged, owner, screens }: {
  c: ConnectionOut; returnTo: string; canChange?: boolean; onChanged?: () => void; owner?: OwnerAgent; screens?: ReactNode
}) {
  if (!c.usable) return null
  if (c.needs_reconnect) {
    return (
      <>
        <p className="text-[12px] text-warning">{c.provider_calls ? DEAD_SIGN_IN : 'Reconnect required.'}</p>
        {c.provider_calls && screens && <Fact label={USED_BY}>{screens}</Fact>}
      </>
    )
  }
  const only = canChange ? null : (
    <span className="block">
      {c.connected_by_email
        ? `Connected by ${c.connected_by_email}; only they can change who uses it.`
        : 'The person who connected it no longer has an account. To change who uses it, disconnect it and connect again.'}
    </span>
  )
  const href = sharePath(c, returnTo)
  if (c.state === 'unshared' && owner) {
    // An unfinished first connect shows as Not finished (its row), so this is a reconnect that didn't finish.
    const name = owner.name || owner.slug
    return (
      <>
        <p className="text-[12px] text-warning">
          {`The last reconnect didn't finish, so ${name} can't use it. Reconnect to fix it.`}
          {only}
        </p>
        <UsedByCanopyWeb c={c} href={href} canChange={canChange} onChanged={onChanged}>{screens}</UsedByCanopyWeb>
      </>
    )
  }
  if (c.state === 'unshared') {
    return (
      <>
        {c.server_use && c.server_reachable ? (
          <p className="text-[12px] text-muted-foreground">
            Project screens and apps can use it. No agents or computers can yet.{' '}
            {canChange && <Link to={href} className={shareLink}>Share</Link>}
            {only}
          </p>
        ) : c.server_use && c.server_reachable === null ? (
          <p className="text-[12px] text-muted-foreground">
            No agents or computers can use it yet.{' '}
            {canChange && <Link to={href} className={shareLink}>Share</Link>}
            {only}
          </p>
        ) : (
          <p className="text-[12px] text-warning">
            Not shared yet: no agent or computer can use it.{' '}
            {canChange && <Link to={href} className={shareLink}>Share</Link>}
            {only}
          </p>
        )}
        <UsedByCanopyWeb c={c} href={href} canChange={canChange} onChanged={onChanged}>{screens}</UsedByCanopyWeb>
      </>
    )
  }
  const machines = c.my_machines ?? []
  const waiting = c.waiting ?? []
  const shared = sharedWith(c, owner?.slug)
  return (
    <div className="space-y-1 text-[12px] text-muted-foreground">
      <Fact label="Shared with" testId="shared-with">
        {shared.length > 0 ? shared.join('; ') : owner ? 'Nobody' : 'No agents'}
        {canChange && <> · <Link to={href} aria-label="Change who can use it" className={shareLink}>Change</Link></>}
      </Fact>
      {machines.length > 0 && (
        <Fact label="Your computers">{machines.map((m) => `${m.name || 'Unnamed computer'} (${m.fingerprint})`).join(', ')}</Fact>
      )}
      <UsedByCanopyWeb c={c} href={href} canChange={canChange} onChanged={onChanged}>{screens}</UsedByCanopyWeb>
      <TeamsWaiting c={c} href={href} canChange={canChange} />
      {(c.unreachable ?? []).map((u) => (
        <p key={u.agent} className="text-warning" data-testid="cant-use">
          {agentCantUse(u.agent, u.reason)}{' '}
          {canChange && <Link to={href} className={shareLink}>{u.reason === 'unvouched' ? 'Confirm runners' : u.reason === 'share_again' ? 'Share again' : 'Open it'}</Link>}
        </p>
      ))}
      {waiting.length > 0 && (
        <p className="text-warning">
          Waiting for a machine that holds it: {waiting.map((w) => (w.agent ? `${w.runner} (${w.agent})` : w.runner)).join(', ')}
          {canChange && <> · <Link to={href} className={shareLink}>Give waiting machines a copy</Link></>}
        </p>
      )}
      {only}
    </div>
  )
}

/** Who has it, each with what it may do: teams first, then agents lent it on their own. */
function sharedWith(c: ConnectionOut, owner?: string): string[] {
  const teamShares = c.team_shares ?? []
  const viaTeam = new Set(teamShares.flatMap((t) => t.agents ?? []))
  const tools = new Map((c.agent_tools ?? []).map((t) => [t.agent, t.tool_classes ?? []] as const))
  const may = (sets: readonly (readonly string[])[]) => {
    const words = new Set(sets.map((s) => presetWords(c.provider, s)))
    return words.size === 0 ? '' : words.size === 1 ? `: ${[...words][0]}` : ': access differs by agent'
  }
  const ofAgents = (slugs: readonly string[]) => slugs.flatMap((a) => (tools.has(a) ? [tools.get(a)!] : []))
  return [
    ...teamShares.map((t) => {
      const n = t.agents?.length ?? 0
      return `${t.name}${n ? ` (${n} ${n === 1 ? 'agent' : 'agents'})` : ''}${may(ofAgents(t.agents ?? []))}`
    }),
    ...(c.statement?.agents ?? []).filter((a) => a !== owner && !viaTeam.has(a)).map((a) => `${a}${may(ofAgents([a]))}`),
  ]
}

function presetWords(provider: string, classes: readonly string[]): string {
  const at = presetOf(provider, classes)
  return (at < 0 ? classes.join(', ') || 'nothing' : presetsFor(provider)[at].label).toLowerCase()
}

/** Everything about a connection nobody needs at a glance, folded: each agent's own access, the runners that
 *  hold it, and the provider's own names for the account and its permissions. */
export function ConnectionDetails({ c, returnTo, canChange = true, onChanged }: {
  c: ConnectionOut; returnTo: string; canChange?: boolean; onChanged?: () => void
}) {
  const scopes = c.scopes ?? []
  const holders = c.holders ?? []
  const active = c.usable && !c.needs_reconnect && c.state === 'active' && !c.granted_from
  const on = c.usable && !c.granted_from && c.provider_calls && c.server_use
  const upgrade = active && canChange && c.v3_ready
  if (!c.instance_url && !scopes.length && !(active && (holders.length || c.agent_tools?.length || c.needs_update?.length)) && !on && !upgrade) return null
  return (
    <details className="text-[12px] text-muted-foreground" data-testid="connection-details">
      <summary className="w-fit cursor-pointer hover:text-foreground">Details</summary>
      <div className="mt-1 space-y-1.5 border-l border-border pl-3">
        {active && <LentTools c={c} onChanged={onChanged} />}
        {active && holders.length > 0 && <Fact label="Held by">{holders.join(', ')}</Fact>}
        {active && <NeedsUpdate runners={c.needs_update ?? []} />}
        {c.instance_url && <Fact label="Address"><span className="break-all">{c.instance_url}</span></Fact>}
        {scopes.length > 0 && <Fact label="Permissions"><span className="break-all">{scopes.map((s) => s.replace(GOOGLE_SCOPE, '')).join(', ')}</span></Fact>}
        {on && <p>{USED_BY_WHY}</p>}
        {upgrade && <p>{UPGRADE_WHY} <Link to={sharePath(c, returnTo)} className={shareLink}>Re-share to upgrade</Link></p>}
      </div>
    </details>
  )
}

/** How many agents joined a team it is shared with since it was last shared: they get nothing until someone with
 *  the owner's passkey shares again (docs/architecture/vault-connections.md). Also said on the agent's Accounts tab. */
export function waitingWords(c: Pick<ConnectionOut, 'team_shares'>): string {
  const n = (c.team_shares ?? []).reduce((sum, t) => sum + (t.waiting_count ?? 0), 0)
  return n === 0 ? '' : `${n} new ${n === 1 ? 'agent' : 'agents'} waiting`
}

function TeamsWaiting({ c, href, canChange }: { c: ConnectionOut; href: string; canChange: boolean }) {
  const words = waitingWords(c)
  if (!words) return null
  return (
    <p data-testid="team-waiting" className="text-warning">
      {words}{canChange && <> — <Link to={href} className={shareLink}>Share</Link></>}
    </p>
  )
}

/** Per lent agent, what it may do with this account's tools (`agent_tools`, only for a provider with MCP tools).
 *  The account's own scopes are still the limit; an admin of the agent changes it, and the API refuses anyone else. */
function LentTools({ c, onChanged }: { c: ConnectionOut; onChanged?: () => void }) {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const rows = c.agent_tools ?? []
  if (rows.length === 0) return null
  async function change(agent: string, index: number) {
    setBusy(agent)
    setError('')
    try {
      await setGrantTools(c.id, agent, [...presetsFor(c.provider)[index].classes])
      onChanged?.()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not change what this agent may do.')
    } finally {
      setBusy('')
    }
  }
  return (
    <Fact label="Each agent may">
      {rows.map((r) => {
        const at = presetOf(c.provider, r.tool_classes)
        const id = `lent-tools-${c.id}-${r.agent}`
        return (
          <p key={r.agent} className="flex flex-wrap items-center gap-2">
            <label htmlFor={id} className="min-w-28">{r.agent}</label>
            <select
              id={id}
              className="rounded border border-border bg-background px-1 py-0.5 text-[12px]"
              value={at}
              disabled={busy === r.agent}
              onChange={(e) => void change(r.agent, Number(e.target.value))}
            >
              {at < 0 && <option value={-1} disabled>{r.tool_classes.join(', ') || 'Nothing'}</option>}
              {presetsFor(c.provider).map((p, i) => <option key={p.label} value={i}>{p.label}</option>)}
            </select>
          </p>
        )
      })}
      <p>{TOOLS_LIMIT}</p>
      {error && <p role="alert" className="text-warning">{error}</p>}
    </Fact>
  )
}

/** Google writes each permission as an address; its last part is the name. */
const GOOGLE_SCOPE = /^https:\/\/www\.googleapis\.com\/auth\//
const USED_BY = 'Project screens'
const NOT_WORKING = 'Not working'
const USED_BY_WHY = 'With Project screens on, projects and apps can use this account with nobody present. '
  + 'If canopy-web were ever hacked, this account could be taken until you disconnect it.'
const UNREACHED = "canopy-web couldn't be reached when this was connected. Connect again to fix it."
const UNREACHED_SHARED = "canopy-web can't open this sign-in. Share it again to fix it; connecting again would stop your machines."
const UNREACHABLE_NOW = "canopy-web can't be reached right now. Nothing needs doing; this usually clears on its own."
const DEAD_SIGN_IN = 'Reconnect required. This sign-in stopped working, so nothing can use it until you connect it again.'

/**
 * "Project screens": whether canopy-web may use this account for project screens and apps, then, for an agent's
 * account, which screens (`children`). Shown only for a provider canopy-web makes calls for. Off is the one change
 * made here: on an unshared connection nothing is signed, so it is a plain switch. Anything else (turning it on,
 * or off once shared) needs a signed share, so it links to the connection's page, which says what it means and
 * asks for the passkey.
 */
function UsedByCanopyWeb({ c, href, canChange, onChanged, children }: {
  c: ConnectionOut; href: string; canChange: boolean; onChanged?: () => void; children?: ReactNode
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (!c.provider_calls) return null
  // Null: the key can't be read right now, so it stays on and nobody is told to reconnect, which
  // would stop an active row's machines. Otherwise switched on with nothing sealed to canopy-web:
  // it can't use it, so don't show it as on.
  const unknown = !!c.server_use && c.server_reachable === null
  const stuck = !!c.server_use && !c.server_reachable && !unknown
  const on = !!c.server_use && !stuck
  async function turnOff() {
    setBusy(true)
    setError('')
    try {
      await turnOffServerUse(c.id)
      onChanged?.()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not turn this off.')
    } finally {
      setBusy(false)
    }
  }
  return (
    <Fact label={USED_BY}>
      <p className="flex flex-wrap items-center gap-x-1.5">
        {canChange && stuck && c.state === 'unshared' ? (
          <>
            <span>{NOT_WORKING}</span>
            <button type="button" aria-label={`Turn off ${USED_BY}`} disabled={busy} onClick={turnOff} className={shareLink}>
              Turn off
            </button>
          </>
        ) : canChange && on && c.state === 'unshared' ? (
          <button
            type="button" role="switch" aria-checked="true" aria-label={USED_BY} disabled={busy} onClick={turnOff}
            className="inline-flex h-4 w-7 items-center justify-end rounded-full bg-primary px-0.5 disabled:opacity-50"
          >
            <span className="h-3 w-3 rounded-full bg-primary-foreground" />
          </button>
        ) : (
          <>
            <span>{stuck ? NOT_WORKING : on ? 'On' : 'Off'}</span>
            {canChange && <span aria-hidden="true">·</span>}
            {canChange && (
              <Link to={on || stuck ? href : `${href}&turn_on=canopy-web`} aria-label={`${on || stuck ? 'Turn off' : 'Turn on'} ${USED_BY}`} className={shareLink}>
                {on || stuck ? 'Turn off' : 'Turn on'}
              </Link>
            )}
          </>
        )}
      </p>
      {stuck && <p className="text-warning">{c.state === 'active' ? UNREACHED_SHARED : UNREACHED}</p>}
      {unknown && <p className="text-muted-foreground">{UNREACHABLE_NOW}</p>}
      {error && <p role="alert" className="text-destructive">{error}</p>}
      {children}
    </Fact>
  )
}

/** The provider rows, grouped by provider, in the order the API listed them. */
function groupByProvider(providers: readonly ProviderOut[]): ProviderOut[][] {
  const groups = new Map<string, ProviderOut[]>()
  for (const p of providers) groups.set(p.name, [...(groups.get(p.name) ?? []), p])
  return [...groups.values()]
}

function workspaceLabel(r: { workspace?: string; workspace_name?: string }): string {
  return r.workspace_name || r.workspace || ''
}

function ProviderSection({
  rows,
  connections,
  nameWorkspaces,
  startPath,
  returnTo,
  busy,
  onDisconnect,
  onChanged,
}: {
  rows: ProviderOut[]
  connections: ConnectionOut[]
  /** The person has connections in more than one workspace: say which each is in. */
  nameWorkspaces: boolean
  startPath: (workspace: string) => string
  returnTo: string
  busy: string | null
  onDisconnect: (c: ConnectionOut) => void
  onChanged: () => void
}) {
  const { name, title } = rows[0]
  const configured = rows.filter((r) => r.configured)
  // A workspace already connected in shows its connection, not another Connect.
  const connectable = configured.filter((r) => !connections.some((c) => c.workspace === r.workspace))
  return (
    <div className="space-y-2" data-testid={`connection-provider-${name}`}>
      <p className="text-[11px] uppercase tracking-wider font-semibold text-muted-foreground">{title}</p>
      {connections.map((c) => {
        // A connection in a workspace the person has left hands out nothing (the CLI
        // says `not_connected`) and its connect page is gone: Disconnect only.
        const missing = c.usable ? missingScopes(c) : ''
        const reconnect = c.usable && (c.needs_reconnect || missing !== '')
        return (
          <div key={c.id} className="flex items-center justify-between gap-4 rounded border border-border bg-muted/40 p-2.5">
            <div className="min-w-0 flex-1 space-y-1 text-[13px]">
              <p className="font-medium text-foreground">{c.account_label}<ClassicalBadge c={c} /></p>
              <p className="text-[12px] text-muted-foreground">
                {[nameWorkspaces && c.usable ? `In ${workspaceLabel(c)}` : '', lastUsed(c)].filter(Boolean).join(' · ')}
              </p>
              <Reach c={c} />
              {!c.usable ? (
                <p className="text-[12px] text-warning">
                  You are no longer in {workspaceLabel(c)}, so this connection no longer works. Disconnect it.
                </p>
              ) : (
                <>
                  <SharingStatus c={c} returnTo={returnTo} onChanged={onChanged} />
                  {!c.needs_reconnect && missing && <p className="text-[12px] text-warning">Reconnect to allow: {missing}</p>}
                </>
              )}
              <ConnectionDetails c={c} returnTo={returnTo} onChanged={onChanged} />
            </div>
            <div className="flex shrink-0 items-center gap-2">
              {reconnect && <ConnectLink label="Reconnect" href={startPath(c.workspace ?? '')} />}
              <Button size="sm" variant="outline" disabled={busy === c.id} onClick={() => onDisconnect(c)}>
                {busy === c.id ? 'Disconnecting…' : 'Disconnect'}
              </Button>
            </div>
          </div>
        )
      })}
      {configured.length === 0 ? (
        <div>
          <Button size="sm" disabled>Connect {title}</Button>
          <p className="mt-1 text-[12px] text-muted-foreground">Not set up in your workspaces</p>
        </div>
      ) : connectable.length > 0 ? (
        <div className="flex flex-wrap gap-2">
          {connectable.map((r) => (
            <ConnectLink
              key={r.workspace}
              label={configured.length > 1 ? `Connect ${title} in ${workspaceLabel(r)}` : `Connect ${title}`}
              href={startPath(r.workspace ?? '')}
            />
          ))}
        </div>
      ) : null}
    </div>
  )
}
