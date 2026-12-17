import { useEffect, useRef, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { getShareState, type ShareStateOut } from '@/api/connections'
import { ApiError } from '@/api/problem'
import { scopedPath } from '@/lib/scopedLinks'
import { Button } from 'canopy-ui/ui'
import { ShareRefused } from '@/vault/connectionShare'
import {
  autoChoice, onlyUnvouched, openOwned, ownerAgentMachines, putOwnerShare, reviewShare, vouchForMachines, type Unvouched,
} from '@/vault/ownerShare'
import { chooseRecipients, type ShareChoice, type Trust } from '@/vault/connectionShare'
import { fingerprint } from '@/vault/zk'
import { failureMessage, outcomeOf, reportConnect, type ConnectStep } from '@/vault/connectReport'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import type { Unlocked } from '@/vault/userKey'
import { safeReturnTo } from './ShareConnectionPage'

const NOT_YOURS = "This connection isn't yours to share."

const linkButton =
  'inline-flex items-center rounded bg-primary px-3 py-1.5 text-[13px] font-medium text-primary-foreground hover:bg-primary/90'
const quietLink = 'text-sm text-primary hover:underline'

/** `agent` is an agent's own connection: the page stores it for that agent (see ConnectedPage).
 *  `person`: the callback already sealed it to the person's vault key, so there is nothing to do. */
type Copy = { text: string; action: 'person' | 'agent'; agent: string; account: string; extra: string }

const KMS_FAILED = "canopy-web couldn't be reached to turn on project screens and apps."
const KMS_LATER = "canopy-web can't be reached right now, so project screens and apps may not work for a moment."

/** What to say, from what the page can read without opening anything. Only `server.reachable`
 *  (the stored sign-in is sealed to canopy-web's key now) lets it say screens can use it:
 *  `server.on` alone is only the switch, and a sign-in made while the key service was failing
 *  leaves it on with nothing sealed (false). Null: the key can't be read right now, which needs
 *  nothing from anyone, so the page goes on as if it could. */
export function copyFor(s: ShareStateOut): Copy {
  const account = s.account_label || s.account_id
  const agent = s.owner_agent ? s.owner_agent.name || s.owner_agent.slug : ''
  const calls = !!s.server?.provider_calls
  const action = agent ? 'agent' : 'person'
  const base = { action, agent, account } as const
  if (calls && s.server?.reachable) {
    return { ...base, extra: '', text: `Connected as ${account} and stored in your vault. Project screens and apps you use can use it now.` }
  }
  if (calls && s.server?.on && s.server.reachable === null) {
    return { ...base, extra: KMS_LATER, text: `Connected as ${account}. ${KMS_LATER}` }
  }
  if (calls && s.server?.on) {
    return { ...base, extra: KMS_FAILED, text: `Connected as ${account}. ${KMS_FAILED}` }
  }
  return { ...base, extra: '', text: `Connected as ${account} and stored in your vault. Nothing uses it yet.` }
}

/**
 * "Connected" (`/w/:workspace/connections/:id/connected`): where a successful sign-in lands. It
 * says plainly what was connected and who can use it now.
 *
 * A person's connection was sealed to their own vault key by the callback: nothing to do, no
 * prompt; Done goes back to where they started (`return_to`), and a quiet link goes on to Share.
 *
 * Connecting an agent means the agent has the account, so this page is part of the connect: it
 * either ends with the agent able to use it or says the connect failed. An agent's connection that
 * is still unshared is stored for that agent right here, with no chooser: on arrival (`just_connected=1`, which the callback adds and this page strips, so
 * a reload or a shared link never prompts) it opens the owner's vault key and shares with that
 * agent alone, through the same functions as the Share screen (`vault/ownerShare`). If the
 * browser wants a click for the passkey, or it fails, a button does the same; a question only
 * a person can answer goes to the Share screen. Nothing lists an unfinished connect (the server
 * leaves it out, and the sweep removes it), so leaving here means the agent is simply not connected.
 */
export function ConnectedPage(): JSX.Element | null {
  const { workspace = '', id = '' } = useParams()
  const [params, setParams] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  const justConnected = useRef(params.get('just_connected') === '1')
  const started = useRef(false)
  const vault = useVaultUnlock()
  const [state, setState] = useState<ShareStateOut | null>(null)
  // The owner's key may not be this browser's (an admin who connected for an agent): the
  // connection is still made, so say so without the details only the share state carries.
  const [unreadable, setUnreadable] = useState(false)
  const [notYours, setNotYours] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [phase, setPhase] = useState<'idle' | 'storing' | 'stored' | 'click' | 'ask' | 'none' | 'vouch'>('idle')
  // The agent's machines nobody has vouched for yet, and the share that left them out: the owner
  // confirms they are the agent's here (`vouch`), or finishes with the ones already vouched for.
  const [unvouched, setUnvouched] = useState<{ machines: Unvouched[]; s: ShareStateOut; choice: ShareChoice; trust: Trust } | null>(null)
  // canopy-web was named in what was just stored, so a stale "couldn't be reached" no longer applies.
  const [webSealed, setWebSealed] = useState(false)
  const [error, setError] = useState('')

  // Read once, then taken off the address: only the sign-in's own landing may prompt.
  useEffect(() => {
    if (!params.has('just_connected')) return
    const next = new URLSearchParams(params)
    next.delete('just_connected')
    setParams(next, { replace: true })
  }, [params, setParams])

  useEffect(() => {
    let cancelled = false
    getShareState(id)
      .then((s) => !cancelled && setState(s))
      .catch((e: unknown) => {
        if (cancelled) return
        if (e instanceof ApiError && e.status === 404) setNotYours(true)
        else if (e instanceof ApiError && e.status === 403) setUnreadable(true)
        else setLoadError(e instanceof Error ? e.message : 'Could not read this connection.')
      })
    return () => { cancelled = true }
  }, [id])

  /** Open the connection and store it for the agent. `auto` is the arrival try: it never opens the
   *  passphrase dialog by itself. The button reads the row again first, so a retry never reuses a
   *  stale one; a stale statement is read again and tried once more on its own. */
  async function store(first: ShareStateOut, auto: boolean, given?: Unlocked) {
    setPhase('storing')
    setError('')
    const trigger = auto ? 'arrival' : 'tap'
    const agentName = first.owner_agent?.slug ?? ''
    let step: ConnectStep = 'unlock'
    const report = (outcome: Parameters<typeof reportConnect>[0]['outcome'], extra: { error?: unknown; machines?: string[] } = {}) =>
      reportConnect({ key: id, agent: agentName, step, trigger, outcome, ...extra })
    try {
      let s = first
      if (!auto && !given) {
        s = await getShareState(id)
        setState(s)
      }
      const key = given ?? await vault.unlock({ passkeyOnly: auto })
      let retried = false
      let choice
      for (;;) {
        try {
          step = 'open'
          const opened = await openOwned(s, key)
          step = 'review'
          const picked = autoChoice(s, opened.statement)
          if (picked.kind === 'ask') {
            report('needs_decision')
            return setPhase('ask')
          }
          choice = picked.choice
          const verdict = reviewShare(s, choice, opened.trust, opened.statement)
          const machines = verdict === 'ask' ? onlyUnvouched(s, choice, opened.trust, opened.statement) : null
          if (machines) {
            report('needs_vouch', { machines: machines.map((m) => m.runnerName) })
            setUnvouched({ machines, s, choice, trust: opened.trust })
            return setPhase('vouch')
          }
          if (verdict !== 'ready') {
            report(verdict === 'none' ? 'no_machines' : 'needs_decision')
            return setPhase(verdict)
          }
          step = 'store'
          await putOwnerShare(s, key, choice, opened.trust)
          report('ok', { machines: ownerAgentMachines(s) })
          break
        } catch (e) {
          if (retried || !(e instanceof ApiError && (e.code === 'statement_stale' || e.code === 'zk_value_changed'))) throw e
          retried = true
          s = await getShareState(id)
          setState(s)
        }
      }
      setWebSealed(!!choice.canopyWeb)
      try {
        setState(await getShareState(id))
      } catch {
        // what was stored stands; the sentence below only loses its latest facts
      }
      setPhase('stored')
    } catch (e) {
      if (e instanceof ShareRefused) {
        report('needs_decision', { error: e })
        return setPhase('ask')
      }
      report(outcomeOf(e), { error: e })
      setPhase('click')
      // Always the browser's actual answer: a hidden one left nobody able to say what went wrong.
      setError(failureMessage(e, trigger))
    }
  }

  /** The owner says these are the agent's machines: vouch with a fresh passkey touch (vouching
   *  needs a recent one), then store again, now reaching them. */
  async function vouchAndStore() {
    if (!unvouched) return
    setPhase('storing')
    setError('')
    const agentName = unvouched.s.owner_agent?.slug ?? ''
    try {
      const key = await vault.unlock()
      await vouchForMachines(unvouched.s, key, unvouched.machines)
      reportConnect({ key: id, agent: agentName, step: 'vouch', trigger: 'tap', outcome: 'ok', machines: unvouched.machines.map((m) => m.runnerName) })
      setUnvouched(null)
      await store(await getShareState(id), false, key)
    } catch (e) {
      reportConnect({ key: id, agent: agentName, step: 'vouch', trigger: 'tap', outcome: outcomeOf(e), error: e })
      setPhase('vouch')
      setError(failureMessage(e, 'tap'))
    }
  }

  /** Store for the machines already vouched for, leaving the rest out until someone vouches. */
  async function storeWithout() {
    if (!unvouched) return
    setPhase('storing')
    setError('')
    try {
      const key = await vault.unlock()
      await putOwnerShare(unvouched.s, key, unvouched.choice, unvouched.trust)
      setWebSealed(!!unvouched.choice.canopyWeb)
      setUnvouched(null)
      setState(await getShareState(id))
      setPhase('stored')
    } catch (e) {
      setPhase('vouch')
      setError(failureMessage(e, 'tap'))
    }
  }

  // Leaving before the agent's connect is stored leaves the agent unconnected: say so first.
  const unfinishedHere = phase === 'vouch' || phase === 'ask' || phase === 'click' || phase === 'none'
  useEffect(() => {
    if (!unfinishedHere) return
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [unfinishedHere])

  const waiting = !!state?.owner_agent && state.state === 'unshared'
  useEffect(() => {
    if (!state || !waiting || !justConnected.current || started.current) return
    started.current = true
    void store(state, true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state, waiting])

  // Only ticks a box on Share the owner can see and untick; carried, never acted on here.
  const agentAsked = params.get('agent')
  const share = `${scopedPath(workspace, `/connections/${id}/share`)}?${new URLSearchParams({
    return_to: returnTo, ...(agentAsked ? { agent: agentAsked } : {}),
  })}`

  if (notYours) {
    return (
      <div className="max-w-2xl space-y-2">
        <p role="alert" className="text-sm text-destructive">{NOT_YOURS}</p>
        <Link to={returnTo} className="text-sm text-primary underline">Back</Link>
      </div>
    )
  }
  if (loadError) return <p className="max-w-2xl text-sm text-destructive">{loadError}</p>
  if (!state && !unreadable) return <div className="h-32 max-w-2xl animate-pulse rounded-lg bg-muted" />

  const copy = state ? copyFor(state) : null
  const agent = copy?.agent ?? ''
  const where = phase === 'idle' ? (waiting && justConnected.current ? 'storing' : waiting ? 'click' : 'plain') : phase
  const withExtra = (lead: string) => (copy?.extra ? `${lead} ${copy.extra}` : lead)
  // A person's reconnect: what they had lent from the earlier connection stopped with it.
  const before = state?.statement as { agents?: unknown[]; my_computers?: unknown[] } | null | undefined
  const lentBefore = (before?.agents?.length ?? 0) + (before?.my_computers?.length ?? 0)
  const reconnect = copy?.action === 'person' && state?.state === 'unshared' && lentBefore > 0
  let text = 'Connected.'
  if (reconnect && copy) text = `Connected as ${copy.account} and stored in your vault. ${lentBefore === 1 ? 'The agent or computer that used it needs' : 'The agents or computers that used it need'} it shared again.`
  else if (copy?.action === 'person') text = copy.text
  else if (copy) {
    const failed = `Connecting ${agent} didn't finish, so ${agent} can't use ${copy.account}.`
    text = where === 'storing' ? `Signed in as ${copy.account}. Finishing the connection for ${agent}…`
      : where === 'stored' ? `Connected ${agent} as ${copy.account}. ${agent} can use it now.${!webSealed && copy.extra ? ` ${copy.extra}` : ''}`
        : where === 'plain' ? withExtra(`${agent} can use it.`)
          : where === 'ask' ? `${failed} It needs a decision from you first.`
            : where === 'vouch' ? `Signed in as ${copy.account}. One step left: confirm which machines are ${agent}'s.`
            : where === 'none' ? `${failed} None of ${agent}'s machines are ready. Try again once one is online.`
            : failed
  }
  const done = <Link to={returnTo} className={linkButton}>Done</Link>
  const machines = state && copy?.action === 'agent' ? ownerAgentMachines(state).join(', ') : ''
  const machineLine = machines && where === 'stored' ? `It's on ${agent}'s machines: ${machines}.` : ''
  const failed = copy?.action === 'agent' && (where === 'click' || where === 'none' || where === 'ask')
  const heading = failed ? 'Not connected' : copy?.action === 'agent' && where === 'vouch' ? 'Almost connected'
    : copy?.action === 'agent' && where === 'storing' ? 'Connecting' : 'Connected'
  const box = failed ? 'border-destructive/30 bg-destructive/10 text-destructive'
    : where === 'vouch' ? 'border-warning/40 bg-warning/10 text-foreground' : 'border-success/30 bg-success/10 text-success'
  // Some of the agent's machines are already vouched for: it can be finished for those alone.
  const partial = !!unvouched && chooseRecipients(unvouched.s, unvouched.choice, unvouched.trust).length > 1
  return (
    <div className="max-w-2xl space-y-4" data-testid="connected">
      <h1 className="text-lg font-semibold text-foreground">{heading}</h1>
      <div className={`space-y-3 rounded border p-3 text-[13px] ${box}`}>
        <p role="status">{text}</p>
        {machineLine && <p>{machineLine}</p>}
        {where === 'vouch' && unvouched && (
          <div data-testid="unvouched" className="space-y-2">
            <p>Nobody you trust has vouched that {unvouched.machines.length === 1 ? 'this machine is' : 'these machines are'} {agent}'s yet, so {agent} can't use {copy?.account} on {unvouched.machines.length === 1 ? 'it' : 'them'}:</p>
            <ul className="space-y-1 pl-1">
              {unvouched.machines.map((m) => (
                <li key={`${m.agentId}:${m.target}`}>
                  {m.runnerName || 'A machine'} <span className="font-mono text-[12px] text-muted-foreground">{fingerprint(m.target)}</span>
                </li>
              ))}
            </ul>
            <p className="text-muted-foreground">
              Confirm only if you know these run {agent}. Once you vouch, they also receive what is shared with {agent} from now on.
            </p>
          </div>
        )}
      </div>
      {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        {reconnect && (
          <>
            <Link to={share} className={linkButton}>Share again</Link>
            <Link to={returnTo} className={quietLink}>Later</Link>
          </>
        )}
        {!reconnect && (!copy || copy.action === 'person') && (
          <>
            {done}
            {copy && <Link to={share} className={quietLink}>Share it with agents or your computers</Link>}
          </>
        )}
        {copy?.action === 'agent' && (where === 'plain' || where === 'stored') && done}
        {copy?.action === 'agent' && where === 'click' && state && (
          <>
            <Button onClick={() => void store(state, false)}>Try again</Button>
            <Link to={returnTo} className={quietLink}>Cancel</Link>
          </>
        )}
        {copy?.action === 'agent' && where === 'none' && state && (
          <>
            <Button onClick={() => void store(state, false)}>Try again</Button>
            <Link to={share} className={quietLink}>Open the Share screen</Link>
          </>
        )}
        {copy?.action === 'agent' && where === 'vouch' && (
          <>
            <Button onClick={() => void vouchAndStore()}>These are {agent}'s machines: finish</Button>
            {partial && <Button variant="outline" onClick={() => void storeWithout()}>Finish without them</Button>}
            <Link to={share} className={quietLink}>Open the connection page</Link>
          </>
        )}
        {copy?.action === 'agent' && where === 'ask' && (
          <>
            <Link to={share} className={linkButton}>Finish connecting {agent}</Link>
            <Link to={returnTo} className={quietLink}>Cancel</Link>
          </>
        )}
      </div>
      {vault.element}
    </div>
  )
}
