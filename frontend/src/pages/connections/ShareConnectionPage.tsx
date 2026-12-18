import { useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { connectionStartPath, getShareState, setGrantTools, setTeamTools, type ShareStateOut } from '@/api/connections'
import { SharedWithList, type SharedWithRow } from '@/components/sharing/SharedWithList'
import { ShareWithPicker, type ShareRecipient } from '@/components/sharing/ShareWithPicker'
import { presetOf, TOOL_PRESETS } from '@/connections/toolPresets'
import { ApiError } from '@/api/problem'
import {
  changedEndorser, leftOut as leftOutOf, shareFormat, ShareRefused, signedComputers, trustFor, vouchersToDecide,
  type OpenedAccount, type ShareChoice, type Trust,
} from '@/vault/connectionShare'
import { canopyWebKeyChanged, openOwned, putOwnerShare, unvouchedMachines, vouchForMachines, wasReconnected } from '@/vault/ownerShare'
import { pinPerson, type Endorser } from '@/vault/trust'
import type { Unlocked } from '@/vault/userKey'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import { fingerprint } from '@/vault/zk'

const FALLBACK = '/settings'

/** Where to go afterwards: a path on this site, else Settings. The query string is
 *  attacker-controllable, so anything that is not a plain absolute path is dropped. */
export function safeReturnTo(given: string | null | undefined): string {
  if (!given || !given.startsWith('/') || given.startsWith('//') || given.includes('\\')) return FALLBACK
  try {
    return new URL(given, 'http://x.invalid').origin === 'http://x.invalid' ? given : FALLBACK
  } catch {
    return FALLBACK
  }
}

const NOT_SHARED = 'Not shared yet: no agent or computer can use it.'
const LOCKED = 'To choose who can use this account, unlock it with your passkey. On the next screen you pick: '
  + 'project screens and apps (Used by canopy-web), your agents, and your computers. Nothing changes until you press Share.'
const TURN_ON_STEPS = 'To turn on Used by canopy-web: unlock with your passkey, keep Project screens and apps ticked, then press Share.'
const PROVIDER_TITLES: Record<string, string> = { salesforce: 'Salesforce', google: 'Google', github: 'GitHub', descript: 'Descript' }

/** "your Salesforce account (jo@x.org)", "Eva's Google (AI) account (eva@x.org)": which
 *  connection this is, in words, naming whose it is. `title`: the app's own name when known. */
export function accountWords(provider: string, label?: string | null, opts: { title?: string; owner?: string } = {}): string {
  const title = opts.title || (PROVIDER_TITLES[provider] ?? provider)
  const whose = opts.owner ? `${opts.owner}'s` : 'your'
  return label ? `${whose} ${title} account (${label})` : `${whose} ${title} account`
}

const RECONNECTED = 'This connection was reconnected. If you did not just do that, stop and tell an admin.'
const CHANGED = 'This connection changed in another tab or computer. Loading it again.'
const RELOCK = 'Unlock your vault key and try again.'
const NOT_YOURS = "This connection isn't yours to share."
const KEY_MOVED = 'To share it, disconnect it in Settings, then connect it again.'
const CANNOT_OPEN = "You can't open this connection's sharing right now."
const CANOPY_WEB_WHY = 'canopy-web can use this account for you, with nobody present. '
  + 'If canopy-web were ever hacked, this account could be taken until you disconnect it.'
const CANOPY_WEB_TURNS_OFF = 'Sharing with agents or your computers turns off project screens and apps for now.'
const CANOPY_WEB_NOT_YET = "This isn't available yet."
const CANOPY_WEB_CHANGED = "canopy-web's lock has changed. Turn this off, or check with your administrator before keeping it on."
const CANOPY_WEB_UNREACHABLE = "Sharing now turns off project screens and apps, because canopy-web can't be reached right now."
const UNSAFE = "This connection can't be opened safely. Reconnect it."
const RSA_SHARE = 'This share is sealed with RSA-4096 keys (connections v3).'
const CLASSICAL_SHARE = 'This share is sealed with classical P-256 keys'
/** What a refusal asks of the owner, shown as they can act on it rather than as "reconnect". */
const ASKS_THE_OWNER = new Set(['key-changed', 'too-many', 'server-key', 'server-unavailable', 'not-v3', 'policy'])

interface Opened {
  account: OpenedAccount
  /** The statement the owner last signed, verified by `openForOwner`: the only source of earlier choices.
   *  `v` 3 names computers by their v3 keys (`signedComputers`) and canopy-web by its RSA kid. */
  statement: { v?: number; agents: string[]; my_computers: string[]; canopy_web?: string } | null
  trust: Trust
}

/**
 * "Share this connection" (`/w/:workspace/connections/:id/share`): where the Connected screen
 * and Settings lead, and where a sign-in lands that named limits or an agent to tick. Your passkey opens the envelope in this browser, which shows which
 * account was connected; the owner then chooses which agents and computers may use it
 * and shares (`vault/connectionShare.ts` signs and seals). canopy-web sees the token only if the
 * owner's share names it (the "Project screens and apps" box, never offered on a lend with limits).
 * Not now leaves it unshared. Settings links here to finish a share later.
 *
 * The unlocked key lives in a ref for this flow only: not in state, not rendered, not sent.
 */
export function ShareConnectionPage(): JSX.Element | null {
  const { workspace = '', id = '' } = useParams()
  const [params] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  // Arrived from "Used by canopy-web → Turn on": start with Project screens and apps ticked.
  const turnOnCanopyWeb = params.get('turn_on') === 'canopy-web'
  // Only ticks a box the owner can see and untick; the statement they sign is what counts.
  const forAgent = params.get('agent') ?? ''
  const navigate = useNavigate()
  const vault = useVaultUnlock()
  const me = useRef<Unlocked | null>(null)
  // Whom the owner accepted here: pinned too, but this holds while storage does not.
  const accepted = useRef<Set<string>>(new Set())

  const [state, setState] = useState<ShareStateOut | null>(null)
  const [loadError, setLoadError] = useState('')
  const [opened, setOpened] = useState<Opened | null>(null)
  const [unsafe, setUnsafe] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [dropped, setDropped] = useState<string[]>([])
  const [notYours, setNotYours] = useState(false)
  const [notOwnerKey, setNotOwnerKey] = useState('')
  const [busy, setBusy] = useState(false)
  // Agents named on their own, and teams (every agent of each is named in the statement).
  const [agents, setAgents] = useState<Set<string>>(new Set())
  const [teams, setTeams] = useState<Set<string>>(new Set())
  const [computers, setComputers] = useState<Set<string>>(new Set())
  const [canopyWebTicked, setCanopyWebTicked] = useState(false)

  useEffect(() => {
    let cancelled = false
    getShareState(id)
      .then((s) => !cancelled && setState(s))
      .catch((e: unknown) => {
        if (cancelled) return
        if (e instanceof ApiError && e.code === 'not_the_owner_key') setNotOwnerKey(e.detail || NOT_YOURS)
        else if (e instanceof ApiError && e.status === 404) setNotYours(true)
        else if (e instanceof ApiError && e.status === 403) setLoadError(e.detail ? `${CANNOT_OPEN} ${e.detail}` : CANNOT_OPEN)
        else setLoadError(e instanceof Error ? e.message : 'Could not read this connection.')
      })
    return () => { cancelled = true; me.current = null }
  }, [id])

  const ownerAgent = state?.owner_agent?.id ?? ''
  const machines = useMemo(
    () => (state?.candidates ?? []).filter((c) => c.kind === 'device' && !c.agent_id && c.mine),
    [state],
  )
  // The box exists only when canopy-web has a key and makes calls for this connection (for this
  // provider, and not lent with limits: the server says so in `provider_calls`); it can be
  // ticked only while this deployment accepts a share that names it.
  const server = state?.server
  const canopyWebShown = (!!server?.available || !!server?.rsa) && !!server?.provider_calls
  const canopyWebEnabled = canopyWebShown && !!server?.statements_enabled
  // Every agent of a chosen team, as the statement must list them (the server checks it).
  const teamAgents = useMemo(() => new Set((state?.teams ?? []).filter((t) => teams.has(t.slug))
    .flatMap((t) => t.agents.map((a) => a.id))), [state, teams])
  const choice: ShareChoice = useMemo(() => ({
    agents: [...new Set([...(ownerAgent ? [ownerAgent] : []), ...agents, ...teamAgents])].sort(),
    myComputers: ownerAgent ? [] : [...computers].sort(),
    canopyWeb: canopyWebEnabled && canopyWebTicked,
  }), [agents, teamAgents, computers, ownerAgent, canopyWebEnabled, canopyWebTicked])
  const leftOut = useMemo(() => (state && opened ? leftOutOf(state, choice, opened.trust) : []), [state, opened, choice])
  const changed = useMemo(() => (opened ? changedEndorser(opened.trust, choice) : undefined), [opened, choice])
  const vouchers = useMemo(() => (opened ? vouchersToDecide(opened.trust, choice) : []), [opened, choice])
  const format = useMemo(() => (state && opened ? shareFormat(state, choice, opened.trust) : null), [state, opened, choice])
  const unvouched = useMemo(() => (state && opened ? unvouchedMachines(state, choice, opened.trust) : []), [state, opened, choice])

  if (notYours) {
    return (
      <div className="max-w-2xl space-y-2">
        <p role="alert" className="text-sm text-destructive">{NOT_YOURS}</p>
        <Link to={returnTo} className="text-sm text-primary underline">Back</Link>
      </div>
    )
  }
  if (notOwnerKey) {
    return (
      <div className="max-w-2xl space-y-2">
        <p role="alert" className="text-sm text-destructive">{notOwnerKey}</p>
        <p className="text-sm text-foreground">{KEY_MOVED}</p>
        <Link to={returnTo} className="text-sm text-primary underline">Back</Link>
      </div>
    )
  }
  if (loadError) return <p className="max-w-2xl text-sm text-destructive">{loadError}</p>
  if (!state) return <div className="h-32 max-w-2xl animate-pulse rounded-lg bg-muted" />

  const expires = state.expires_at ? new Date(state.expires_at) : null
  const reconnect = connectionStartPath(state.provider, workspace, returnTo) + (
    // Reconnecting must not quietly lift the limits this one was made with.
    (expires ? `&lend_minutes=${Math.min(10080, Math.max(5, Math.ceil((expires.getTime() - Date.now()) / 60000)))}` : '')
    + (state.owner_turns_only ? '&owner_turns_only=1' : ''))

  /** Open `s` with `key` and seed the choices: `keep` (what is ticked now) or else what the
   *  verified statement last named, cut down to the agents and computers listed below. */
  async function openWith(s: ShareStateOut, key: Unlocked, keep?: ShareChoice, keepTeams?: Set<string>) {
    const { account, statement, trust } = await openOwned(s, key, accepted.current)
    const listedAgents = new Set(s.agents.map((a) => a.id))
    const listedMachines = new Set(s.candidates.filter((c) => c.kind === 'device' && !c.agent_id && c.mine).map((c) => c.target))
    // The box starts from what the owner signed, never from the row's served `on`. Only an
    // unshared row has no statement in force, and there `on` is canopy-web's own sealing at sign-in.
    setCanopyWebTicked(keep ? !!keep.canopyWeb : turnOnCanopyWeb || (s.state === 'unshared' ? !!s.server?.on : !!statement?.canopy_web))
    const asked = s.agents.filter((a) => a.slug === forAgent).map((a) => a.id)
    const wantAgents = keep ? keep.agents : statement?.agents ?? asked
    const wantComputers = s.owner_agent ? [] : keep ? keep.myComputers : signedComputers(s, statement)
    const lost = [
      ...wantAgents.filter((a) => !listedAgents.has(a)).map((a) => `agent ${a} (you no longer administer it)`),
      ...wantComputers.filter((c) => !listedMachines.has(c)).map((c) => `computer ${fingerprint(c)} (no longer one of yours)`),
    ]
    // Agents that come with a team are the team's, not named on their own; one that left a team it was lent
    // through is dropped (shown under the team until saved).
    const wantTeams = keepTeams ?? new Set((s.teams ?? []).filter((t) => t.shared).map((t) => t.slug))
    const viaTeams = new Set((s.teams ?? []).filter((t) => wantTeams.has(t.slug))
      .flatMap((t) => [...t.agents.map((a) => a.id), ...(t.left ?? [])]))
    me.current = key
    setState(s)
    setTeams(new Set(wantTeams))
    setAgents(new Set(wantAgents.filter((a) => listedAgents.has(a) && !viaTeams.has(a))))
    setComputers(new Set(wantComputers.filter((c) => listedMachines.has(c))))
    setDropped(lost)
    setOpened({ account, statement, trust })
  }

  /** The only passkey prompt on this page, and only from the button: a prompt on arrival would
   *  come before the person can see what it is for, and a refused one would mean asking twice. */
  async function unlock(s: ShareStateOut) {
    setBusy(true)
    setError('')
    setNotice('')
    setUnsafe(false)
    try {
      const key = await vault.unlock()
      try {
        await openWith(s, key)
      } catch (e) {
        // Without the RSA key this unlock should have opened, unlocking again is the fix, not a reconnect.
        if (e instanceof ShareRefused && e.code !== 'no-rsa') setUnsafe(true)
        else throw e
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not unlock your vault key.')
    } finally {
      setBusy(false)
    }
  }

  async function share(s: ShareStateOut, o: Opened) {
    const key = me.current
    if (!key) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await putOwnerShare(s, key, choice, o.trust, [...teams].sort())
      me.current = null
      navigate(returnTo)
    } catch (e) {
      if (e instanceof ApiError && (e.code === 'statement_stale' || e.code === 'zk_value_changed')) {
        setNotice(CHANGED)
        try {
          await openWith(await getShareState(s.id), key, choice, teams)
        } catch (again) {
          if (again instanceof ShareRefused) setUnsafe(true)
          else setError(again instanceof Error ? again.message : 'Could not read this connection.')
        }
      } else if (e instanceof ShareRefused && (e.code === 'no-scalar' || e.code === 'bad-owner-key' || e.code === 'no-rsa')) {
        me.current = null
        setOpened(null)
        setError(RELOCK)
      } else if (e instanceof ShareRefused && !ASKS_THE_OWNER.has(e.code)) setUnsafe(true)
      else setError(e instanceof Error ? e.message : 'Could not share this connection.')
    } finally {
      setBusy(false)
    }
  }

  /** The owner read this person's name and fingerprint and accepted them: pin them, as
   *  everywhere else, and read again. `buildShare` then names them in `endorsers`. */
  async function trustVoucher(s: ShareStateOut, o: Opened, voucher: Endorser) {
    const key = me.current
    if (!key) return
    setBusy(true)
    setError('')
    try {
      pinPerson(voucher.by, voucher.jkt, voucher.email)
      accepted.current.add(voucher.by)
      setOpened({ ...o, trust: await trustFor(s, key, { accept: accepted.current }) })
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not trust them.')
    } finally {
      setBusy(false)
    }
  }

  /** The owner confirms the left-out machines are those agents': vouch with the key this page
   *  already opened (a step-up that has lapsed is asked again by the API client's middleware),
   *  then read the connection again with the same choices. */
  async function vouch(s: ShareStateOut) {
    setBusy(true)
    setError('')
    try {
      const key = me.current ?? await vault.unlock()
      await vouchForMachines(s, key, unvouched)
      await openWith(await getShareState(s.id), key, choice, teams)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not vouch for these machines.')
    } finally {
      setBusy(false)
    }
  }

  const toggle = (set: Set<string>, setter: (s: Set<string>) => void, key: string) => {
    const next = new Set(set)
    if (!next.delete(key)) next.add(key)
    setter(next)
  }
  // A first share has to reach someone. Once shared, unticking everyone is how the last
  // grant is withdrawn: a statement naming nobody, signed like any other.
  const nothingToShare = !opened?.statement && choice.agents.length === 0 && choice.myComputers.length === 0
    && !choice.canopyWeb
  // A reconnect clears the writer's signature; canopy-web may then write its own (a device) while
  // the row is still unshared, which must not hide the warning.
  const reconnected = !!opened && wasReconnected(state, opened.statement)
  // A v3 statement names canopy-web by its RSA recipient key, so that is the key to compare.
  const keyChanged = !!opened && (opened.statement?.v === 3
    ? !!opened.statement.canopy_web && !!choice.canopyWeb && !!server?.rsa?.kid && server.rsa.kid !== opened.statement.canopy_web
    : canopyWebKeyChanged(state, opened.statement, choice))
  const unreachableOn = !!server && !server.available && !server.rsa && !!server.on
  const ownerName = state.owner_agent ? state.owner_agent.name || state.owner_agent.slug : ''
  const words = accountWords(state.provider, state.account_label, { title: state.title, owner: ownerName })
  // An agent's first connect: nothing lists it as connected until this is saved.
  const finishing = !!ownerName && state.state === 'unshared' && !opened?.statement
  const saved = !!opened?.statement
  const toolsOf = new Map((state.agent_tools ?? []).map((t) => [t.agent, t.tool_classes]))
  const agentById = new Map(state.agents.map((a) => [a.id, a]))
  const toolSelect = (label: string, classes: readonly string[], change: (classes: string[]) => Promise<unknown>) => {
    const at = presetOf(classes)
    return (
      <select
        aria-label={`What ${label} may do`}
        className="rounded border border-border bg-background px-1 py-0.5 text-[12px]"
        value={at}
        disabled={busy}
        onChange={(e) => void changeTools(() => change([...TOOL_PRESETS[Number(e.target.value)].classes]))}
      >
        {at < 0 && <option value={-1} disabled>{classes.join(', ') || 'Nothing'}</option>}
        {TOOL_PRESETS.map((p, i) => <option key={p.label} value={i}>{p.label}</option>)}
      </select>
    )
  }
  const NEW_TOOLS = <span className="text-[12px] text-muted-foreground">Read only, once saved</span>
  const rows: SharedWithRow[] = [
    ...(state.owner_agent ? [{ key: state.owner_agent.id, kind: 'agent' as const, name: state.owner_agent.name || state.owner_agent.slug, note: 'its owner', fixed: true }] : []),
    ...(state.teams ?? []).filter((t) => teams.has(t.slug)).map((t): SharedWithRow => {
      const waiting = new Set(t.waiting ?? [])
      return {
        key: t.slug, kind: 'team', name: t.name,
        note: t.shared ? (waiting.size ? `${waiting.size} new ${waiting.size === 1 ? 'agent' : 'agents'} join when you save` : undefined) : 'shared when you save',
        warn: waiting.size > 0 || !t.shared,
        control: t.shared ? toolSelect(t.name, t.tool_classes, (c) => setTeamTools(state.id, t.slug, c)) : NEW_TOOLS,
        members: [
          ...t.agents.map((a) => ({ key: a.id, kind: 'agent' as const, name: a.name, note: waiting.has(a.id) ? 'joins when you save' : undefined, warn: waiting.has(a.id) })),
          ...(t.left ?? []).filter((id) => !agents.has(id)).map((id) => ({
            key: id, kind: 'agent' as const, name: agentById.get(id)?.name ?? 'An agent', note: 'left the team: no longer has it', warn: true })),
        ],
      }
    }),
    ...[...agents].filter((id) => id !== ownerAgent).map((id): SharedWithRow => {
      const a = agentById.get(id)
      const classes = a ? toolsOf.get(a.slug) : undefined
      return {
        key: id, kind: 'agent', name: a?.name ?? id,
        note: classes ? undefined : 'shared when you save', warn: !classes,
        control: a && classes ? toolSelect(a.name, classes, (c) => setGrantTools(state.id, a.slug, c)) : NEW_TOOLS,
      }
    }),
  ]
  const choices: ShareRecipient[] = [
    ...(state.teams ?? []).filter((t) => !teams.has(t.slug)).map((t) => ({
      kind: 'team' as const, id: t.slug, name: t.name, group: 'Teams',
      detail: t.agents.length ? t.agents.map((a) => a.name).join(', ') : 'no agents yet',
    })),
    ...state.agents.filter((a) => a.id !== ownerAgent && !agents.has(a.id) && !teamAgents.has(a.id))
      .map((a) => ({ kind: 'agent' as const, id: a.id, name: a.name, group: 'Agents' })),
  ]
  const add = (c: ShareRecipient) => {
    if (c.kind === 'team') {
      const members = new Set((state.teams ?? []).find((t) => t.slug === c.id)?.agents.map((a) => a.id) ?? [])
      setTeams(new Set([...teams, c.id]))
      // Its agents now come with the team.
      setAgents(new Set([...agents].filter((a) => !members.has(a))))
    } else {
      setAgents(new Set([...agents, c.id]))
    }
  }
  const remove = (r: SharedWithRow) => {
    if (r.kind === 'team') toggle(teams, setTeams, r.key)
    else toggle(agents, setAgents, r.key)
  }
  /** What an agent or a team may do changes at once, with no passkey (a guardrail, not the account's limit). */
  async function changeTools(run: () => Promise<unknown>) {
    setBusy(true)
    setError('')
    try {
      await run()
      const fresh = await getShareState(id)
      setState(fresh)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change what it may do.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="max-w-2xl space-y-4" data-testid="share-connection">
      <h1 className="text-lg font-semibold text-foreground">
        {finishing ? `Finish connecting ${ownerName}` : `Who can use ${words}`}
      </h1>

      {unsafe ? (
        <div role="alert" className="space-y-2 rounded border border-destructive/30 bg-destructive/10 p-3 text-[13px] text-destructive">
          <p>{UNSAFE}</p>
          <a href={reconnect} className="inline-flex rounded bg-primary px-3 py-1.5 text-[13px] font-medium text-primary-foreground hover:bg-primary/90">
            Reconnect
          </a>
        </div>
      ) : !opened ? (
        <div className="space-y-3">
          {turnOnCanopyWeb && <p data-testid="turn-on-steps" className="text-sm font-medium text-foreground">{TURN_ON_STEPS}</p>}
          <p className="text-sm text-muted-foreground">{LOCKED}</p>
          <Button onClick={() => void unlock(state)} disabled={busy}>Unlock with your passkey</Button>
          {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
          {vault.element}
        </div>
      ) : (
        <div className="space-y-4">
          <div>
            {state.account_label ? (
              <>
                <p className="text-sm font-medium text-foreground">Connected as {state.account_label}</p>
                <p className="text-[12px] text-muted-foreground">Account ID: {opened.account.account_id}</p>
              </>
            ) : (
              <p className="text-sm font-medium text-foreground">Connected as {opened.account.account_id}</p>
            )}
            {opened.account.instance_url && (
              <p className="text-[12px] text-muted-foreground">{opened.account.instance_url}</p>
            )}
          </div>
          {reconnected && (
            <p role="alert" className="rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">{RECONNECTED}</p>
          )}
          {(expires || state.owner_turns_only) && (
            <ul data-testid="lend-limits" className="list-disc space-y-1 rounded border border-border bg-muted/40 p-3 pl-7 text-[13px] text-foreground">
              {expires && (
                <li>
                  It ends by itself at {expires.toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}: canopy
                  stops handing it out and the sign-in is revoked soon after. You can end it sooner.
                </li>
              )}
              {state.owner_turns_only && <li>Agents use it only for work you start, never for anyone else who asks them.</li>}
            </ul>
          )}
          {finishing && (
            <p data-testid="finishing" className="rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
              {ownerName} isn't connected until you press Finish. A connection nobody finishes is removed after an hour.
            </p>
          )}
          <p className="text-sm text-muted-foreground">
            {ownerName ? `${ownerName} uses ${words}. You can also lend it to other agents you administer.` : 'Choose who may use it.'}
          </p>

          <section className="space-y-2" aria-labelledby="who-can-use-it">
            <h3 id="who-can-use-it" className="text-sm font-semibold text-foreground">Who can use it</h3>
            <SharedWithList rows={rows} onRemove={remove} disabled={busy} empty={saved ? 'No agent can use it.' : 'No agent can use it yet.'} />
            <ShareWithPicker
              choices={choices}
              onAdd={add}
              disabled={busy}
              label="Add a team or an agent"
              empty={state.agents.length === 0 && (state.teams ?? []).length === 0
                ? `You administer no agents in the ${workspace} workspace. A connection is lent only to agents you `
                  + "administer in the workspace it was made in: for an agent in another workspace, connect again from "
                  + "that workspace; for one you don't administer, ask its admin."
                : 'Everyone you could share it with already has it.'}
              testId="share-with"
            />
            <p className="text-[12px] text-muted-foreground">
              Sharing with a team lends it to every agent in the team. An agent that joins the team later waits until
              you save here again; one that leaves stops at once.
            </p>
          </section>

          {!ownerAgent && (
            <fieldset className="space-y-2">
              <legend className="text-sm font-semibold text-foreground">Use on my computers</legend>
              {machines.length === 0 && (
                <p className="text-[13px] text-muted-foreground">No enrolled computers. Run: canopy vault device --enroll</p>
              )}
              {machines.map((m) => (
                <div key={m.target} className="flex items-start gap-2 text-sm">
                  <input
                    id={`m-${m.target}`}
                    type="checkbox"
                    aria-label={m.runner_name || 'Unnamed computer'}
                    checked={computers.has(m.target)}
                    disabled={busy}
                    onChange={() => toggle(computers, setComputers, m.target)}
                  />
                  <label htmlFor={`m-${m.target}`} className="space-y-0.5">
                    <span className="block">{m.runner_name || 'Unnamed computer'}</span>
                    <span className="block font-mono text-[12px] text-muted-foreground">{fingerprint(m.target)}</span>
                  </label>
                </div>
              ))}
              {machines.length > 0 && (
                <p className="text-[12px] text-muted-foreground">
                  Check the fingerprint against the one on that computer: it is the only way to tell it from one canopy invented.
                </p>
              )}
            </fieldset>
          )}

          {canopyWebShown && (
            <fieldset className="space-y-1">
              <legend className="text-sm font-semibold text-foreground">Project screens and apps</legend>
              <div className="flex items-start gap-2 text-sm">
                <input
                  id="canopy-web"
                  type="checkbox"
                  aria-label="Project screens and apps"
                  aria-describedby="canopy-web-why"
                  checked={canopyWebEnabled && canopyWebTicked}
                  disabled={busy || !canopyWebEnabled}
                  onChange={() => setCanopyWebTicked(!canopyWebTicked)}
                />
                <label htmlFor="canopy-web" id="canopy-web-why" className="space-y-0.5 text-[13px] text-muted-foreground">
                  {CANOPY_WEB_WHY}
                </label>
              </div>
              {!canopyWebEnabled && (
                <p data-testid="canopy-web-unavailable" className="text-[13px] text-muted-foreground">
                  {server?.on ? CANOPY_WEB_TURNS_OFF : CANOPY_WEB_NOT_YET}
                </p>
              )}
            </fieldset>
          )}

          {keyChanged && (
            <p data-testid="canopy-web-key-changed" role="alert" className="text-[13px] text-destructive">{CANOPY_WEB_CHANGED}</p>
          )}
          {unreachableOn && (
            <p data-testid="canopy-web-unreachable" className="text-[13px] text-foreground">{CANOPY_WEB_UNREACHABLE}</p>
          )}

          {format && (
            <details className="text-[13px] text-muted-foreground">
              <summary className="cursor-pointer">Details</summary>
              <p data-testid="share-format" className="text-[13px] text-muted-foreground">
              {format.v === 3
                ? `${RSA_SHARE}${format.why ? ` ${format.why}` : ''}`
                : `${CLASSICAL_SHARE}, not RSA-4096${format.why ? `, because ${format.why}` : ''}. Share again once that changes to move it to RSA-4096.`}
            </p>
            </details>
          )}
          {leftOut.length > 0 && (
            <ul data-testid="left-out" className="space-y-1 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
              {leftOut.map((d) => (
                <li key={`${d.agent_id}:${d.target}`}>
                  {d.runner_name || 'A computer'} <span className="font-mono text-[12px] text-muted-foreground">{fingerprint(d.target)}</span> will be left out: {d.why}.
                </li>
              ))}
              {unvouched.length > 0 && (
                <li className="space-y-1 pt-1">
                  <p className="text-muted-foreground">
                    Vouch only if you know they run {[...new Set(unvouched.map((m) => m.agentName))].join(' and ')}. Once you
                    do, they also receive what is shared with {unvouched.length === 1 || new Set(unvouched.map((m) => m.agentName)).size === 1 ? 'that agent' : 'those agents'} from now on.
                  </p>
                  <Button size="sm" variant="outline" disabled={busy} onClick={() => void vouch(state)}>
                    Vouch for {unvouched.length === 1 ? 'this machine' : `these ${unvouched.length} machines`}
                  </Button>
                </li>
              )}
            </ul>
          )}
          {vouchers.length > 0 && !changed && (
            <div data-testid="vouchers" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
              {vouchers.map((v) => (
                <div key={v.by} className="space-y-1">
                  <p>
                    {v.email || 'Someone'} vouches for machines you have chosen, and this browser has not trusted
                    them yet. Check this fingerprint with them first:
                  </p>
                  <p className="font-mono text-[12px] text-muted-foreground">{fingerprint(v.jkt)}</p>
                  <Button size="sm" variant="outline" disabled={busy} onClick={() => void trustVoucher(state, opened, v)}>
                    Trust {v.email || 'this person'}’s vouching
                  </Button>
                </div>
              ))}
            </div>
          )}
          {changed && (
            <p role="alert" className="rounded border border-destructive/30 bg-destructive/10 p-3 text-[13px] text-destructive">
              {changed.email || 'Someone'}’s vault key changed since this browser last trusted it. Confirm with
              them before sharing: nothing was sent.
            </p>
          )}
          {notice && <p role="status" className="text-[13px] text-foreground">{notice}</p>}
          {dropped.length > 0 && (
            <p data-testid="dropped" className="text-[13px] text-foreground">
              Not carried over from before: {dropped.join('; ')}.
            </p>
          )}
          {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}

          <p className="text-[13px] text-muted-foreground">{state.state === 'unshared' && !finishing ? NOT_SHARED : null}</p>
          <div className="flex gap-2">
            <Button onClick={() => void share(state, opened)} disabled={busy || nothingToShare || !!changed}>
              {finishing ? `Finish connecting ${ownerName}` : 'Save with passkey'}
            </Button>
            <Button variant="outline" onClick={() => navigate(returnTo)} disabled={busy}>{finishing ? 'Cancel' : 'Not now'}</Button>
          </div>
        </div>
      )}
    </div>
  )
}
