import { useEffect, useRef, useState, type JSX, type ReactNode } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { getShareState, type ShareStateOut } from '@/api/connections'
import { ApiError } from '@/api/problem'
import { scopedPath } from '@/lib/scopedLinks'
import { Button } from 'canopy-ui/ui'
import { ownerAgentMachines } from '@/vault/ownerShare'
import { fingerprint } from '@/vault/zk'
import { safeReturnTo } from './connectionWords'
import { unfinished, useFinishAgentConnect, type Finish } from './useFinishAgentConnect'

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

/** "a, b and c" for a few; "18 of Eva's computers" past that, where a list stops being read. */
export function computersLine(agent: string, names: string[]): string {
  if (!names.length) return ''
  if (names.length > 3) return `It's on ${names.length} of ${agent}'s computers.`
  return `It's on ${agent}'s ${names.length === 1 ? 'computer' : 'computers'}: ${names.join(', ')}.`
}

/**
 * "Connected" (`/w/:workspace/connections/:id/connected`): where a successful sign-in lands. It
 * says plainly what was connected and who can use it now.
 *
 * A person's connection was sealed to their own vault key by the callback: nothing to do, no
 * prompt; Done goes back to where they started (`return_to`), and a quiet link goes on to Share.
 *
 * Connecting an agent means the agent has the account, so this page is part of the connect: it
 * ends with the agent able to use it, or says plainly what is left. On arrival
 * (`just_connected=1`, which the callback adds and this page strips, so a reload or a shared
 * link never prompts by itself) it finishes the connect with one passkey touch
 * (`useFinishAgentConnect`). Every way out that leaves it unfinished goes back to `return_to`,
 * where the agent's row says Not finished with a Finish link to the connection's page; the only other
 * exit is that screen, for a decision only it can take.
 */
export function ConnectedPage(): JSX.Element | null {
  const { workspace = '', id = '' } = useParams()
  const [params, setParams] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  const justConnected = useRef(params.get('just_connected') === '1')
  const started = useRef(false)
  const [state, setState] = useState<ShareStateOut | null>(null)
  // The owner's key may not be this browser's (an admin who connected for an agent): the
  // connection is still made, so say so without the details only the share state carries.
  const [unreadable, setUnreadable] = useState(false)
  const [notYours, setNotYours] = useState(false)
  const [loadError, setLoadError] = useState('')
  const { finish, store, confirm, withoutThem, element } = useFinishAgentConnect(id, setState)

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

  const waiting = !!state?.owner_agent && state.state === 'unshared'
  useEffect(() => {
    if (!state || !waiting || !justConnected.current || started.current) return
    started.current = true
    void store(state, true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state, waiting])

  // Leaving before the agent's connect is stored leaves the agent unconnected: say so first.
  const leaveWarns = unfinished(finish)
  useEffect(() => {
    if (!leaveWarns) return
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [leaveWarns])

  // Only offers that agent on the connection's page, where the owner shares with it; carried, never acted on here.
  const agentAsked = params.get('agent')
  const share = `${scopedPath(workspace, `/connections/${id}`)}?${new URLSearchParams({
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
  const done = <Link to={returnTo} className={linkButton}>Done</Link>
  const cancel = <Link to={returnTo} className={quietLink}>Cancel</Link>
  if (!copy || copy.action === 'person') {
    // A person's reconnect: what they had lent from the earlier connection stopped with it.
    const before = state?.statement as { agents?: unknown[]; my_computers?: unknown[] } | null | undefined
    const lentBefore = (before?.agents?.length ?? 0) + (before?.my_computers?.length ?? 0)
    const reconnect = !!copy && state?.state === 'unshared' && lentBefore > 0
    const text = !copy ? 'Connected.' : reconnect
      ? `Connected as ${copy.account} and stored in your vault. ${lentBefore === 1 ? 'The agent or computer that used it needs' : 'The agents or computers that used it need'} it shared again.`
      : copy.text
    return (
      <Frame heading="Connected" tone="ok" text={text} element={element}>
        {reconnect ? (
          <>
            <Link to={share} className={linkButton}>Share again</Link>
            <Link to={returnTo} className={quietLink}>Later</Link>
          </>
        ) : (
          <>
            {done}
            {copy && <Link to={share} className={quietLink}>Share it with agents or your computers</Link>}
          </>
        )}
      </Frame>
    )
  }

  // An agent's connection. Before the arrival try has started, a waiting one is one tap from done.
  const now: Finish | { kind: 'plain' } = finish
    ?? (waiting ? (justConnected.current ? { kind: 'storing' } : { kind: 'tap' }) : { kind: 'plain' })
  const { agent, account } = copy
  const notConnected = `Connecting ${agent} didn't finish, so ${agent} can't use ${account}.`
  const retry = state && <Button onClick={() => void store(state, false)}>Try again</Button>
  switch (now.kind) {
    case 'plain':
      return <Frame heading="Connected" tone="ok" text={copy.extra ? `${agent} can use it. ${copy.extra}` : `${agent} can use it.`} element={element}>{done}</Frame>
    case 'storing':
      return (
        <Frame heading="Connecting" tone="ok" text={`Signed in as ${account}. Finishing the connection for ${agent}…`} element={element}
          detail={<p className="text-muted-foreground">Your passkey locks it in your vault so only {agent}'s computers can open it.</p>} />
      )
    case 'tap':
      return (
        <Frame heading="One step left" tone="warn" text={`Signed in as ${account}. Finish to lock it in your vault for ${agent}, with your passkey.`} element={element}>
          {state && <Button onClick={() => void store(state, false)}>Finish</Button>}
          {cancel}
        </Frame>
      )
    case 'confirm':
      return (
        <Frame heading="One step left" tone="warn" error={now.error} element={element}
          text={`Signed in as ${account}. Confirm the computers ${agent} runs on, so ${agent} can use it there. You do this once per computer.`}
          detail={
            <details data-testid="unvouched" className="text-[13px]">
              <summary className="cursor-pointer text-muted-foreground">Which computers?</summary>
              <ul className="mt-1 space-y-1 pl-1">
                {now.machines.map((m) => (
                  <li key={`${m.agentId}:${m.target}`}>
                    {m.runnerName || 'A computer'} <span className="font-mono text-[12px] text-muted-foreground">{fingerprint(m.target)}</span>
                  </li>
                ))}
              </ul>
              <p className="mt-1 text-muted-foreground">
                Confirm only if you know these run {agent}. They also get what is shared with {agent} from now on.
              </p>
            </details>
          }>
          <Button onClick={() => void confirm()}>Confirm and finish</Button>
          {now.partial && <Button variant="outline" onClick={() => void withoutThem()}>Finish without them</Button>}
          {cancel}
        </Frame>
      )
    case 'stored': {
      const line = state ? computersLine(agent, ownerAgentMachines(state)) : ''
      const extra = !now.webSealed && copy.extra ? ` ${copy.extra}` : ''
      return (
        <Frame heading="Connected" tone="ok" text={`Connected ${agent} as ${account}. ${agent} can use it now.${extra}`}
          detail={line && <p>{line}</p>} element={element}>
          {done}
        </Frame>
      )
    }
    case 'ask':
      return (
        <Frame heading="Not connected" tone="bad" text={`${notConnected} It needs a decision from you first.`} element={element}>
          <Link to={share} className={linkButton}>Finish connecting {agent}</Link>
          {cancel}
        </Frame>
      )
    case 'none':
      return (
        <Frame heading="Not connected" tone="bad" text={`${notConnected} None of ${agent}'s computers are ready. Try again once one is online.`} element={element}>
          {retry}{cancel}
        </Frame>
      )
    case 'failed':
      return <Frame heading="Not connected" tone="bad" text={notConnected} error={now.error} element={element}>{retry}{cancel}</Frame>
  }
}

const TONES = {
  ok: 'border-success/30 bg-success/10 text-success',
  warn: 'border-warning/40 bg-warning/10 text-foreground',
  bad: 'border-destructive/30 bg-destructive/10 text-destructive',
}

/** The page's one layout: a heading, the status box, an error the browser gave, then the ways out. */
function Frame({ heading, tone, text, detail, error, element, children }: {
  heading: string; tone: keyof typeof TONES; text: string; detail?: ReactNode; error?: string
  element: ReactNode; children?: ReactNode
}): JSX.Element {
  return (
    <div className="max-w-2xl space-y-4" data-testid="connected">
      <h1 className="text-lg font-semibold text-foreground">{heading}</h1>
      <div className={`space-y-3 rounded border p-3 text-[13px] ${TONES[tone]}`}>
        <p role="status">{text}</p>
        {detail}
      </div>
      {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">{children}</div>
      {element}
    </div>
  )
}
