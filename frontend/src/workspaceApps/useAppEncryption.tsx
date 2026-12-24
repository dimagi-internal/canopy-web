import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Button, Loading } from 'canopy-ui/ui'
import { Link } from 'react-router-dom'
import { getAppVault, type AppVault, type InstalledApp } from '@/api/workspaceApps'
import { useAuth } from '@/auth/AuthProvider'
import {
  approveVersion, changeAppKey, holdsKey, letIn, openAppVault, resealAll, setUpAppVault, waitingFor,
  type OpenApp, type Waiting,
} from '@/vault/appVault'
import type { Unlocked } from '@/vault/operations'
import { usePersonTrust } from '@/vault/PersonTrustPrompt'
import { useVaultUnlock } from '@/vault/useVaultUnlock'

/** How long the app stays open in a tab nobody is looking at. */
export const LOCK_AFTER_MS = 15 * 60 * 1000

/**
 * The key of an app with encrypted collections, for its live member pages (docs/architecture/app-encryption.md):
 * set it up, wait to be let in, unlock it, look at a new version before it opens the data, let others in and
 * change the key. The opened key lives in this hook's state only: a reload, Lock, or 15 minutes with the tab
 * hidden forgets it.
 *
 * `gate` stands in for the page until the key is open and the live version is one a holder approved; `bar`
 * sits above the page after that. Both null for an app that needs no key.
 */
export function useAppEncryption(workspace: string, app: InstalledApp | null, active: boolean, onStaleApp: () => void):
    { appKey: OpenApp | null; gate: ReactNode; bar: ReactNode } {
  const on = active && !!app?.needs_key
  const appKeyName = app?.key ?? ''
  const { user } = useAuth()
  const me = String(user?.user_id ?? '')
  const [state, setState] = useState<AppVault | null>(null)
  const [open, setOpen] = useState<OpenApp | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [left, setLeft] = useState(0)
  const { unlock, element: unlockPrompt } = useVaultUnlock()
  const { confirm, element: trustPrompt } = usePersonTrust()

  const load = useCallback(async () => {
    setError('')
    try {
      setState(await getAppVault(workspace, appKeyName))
    } catch (e) {
      setError(message(e))
    }
  }, [workspace, appKeyName])

  useEffect(() => {
    setState(null)
    setOpen(null)
    setLeft(0)
    if (on) void load()
  }, [on, load])

  // A tab left behind locks itself. Checked again on the way back: a sleeping laptop runs no timers.
  const isOpen = open !== null
  useEffect(() => {
    if (!isOpen) return
    let left = 0
    let timer = 0
    const changed = () => {
      window.clearTimeout(timer)
      if (document.hidden) {
        left = Date.now()
        timer = window.setTimeout(() => setOpen(null), LOCK_AFTER_MS)
      } else if (left && Date.now() - left >= LOCK_AFTER_MS) {
        setOpen(null)
      } else {
        left = 0
      }
    }
    changed()
    document.addEventListener('visibilitychange', changed)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', changed)
    }
  }, [isOpen])

  if (!on || !app) return { appKey: null, gate: null, bar: null }

  const ref = { workspace, key: app.key }
  const run = async (what: string, fn: () => Promise<void>) => {
    setBusy(what)
    setError('')
    try {
      await fn()
    } catch (e) {
      setError(message(e))
    } finally {
      setBusy('')
    }
  }
  /** Older records are encrypted in the background: they read the same meanwhile. */
  const catchUp = (s: AppVault, key: OpenApp) => {
    const todo = s.clear + s.stale
    setLeft(todo)
    if (todo) {
      resealAll(ref, key, setLeft).then((still) => {
        setLeft(0)
        if (still) setError(`${still} older record${still === 1 ? ' is' : 's are'} not encrypted with the current key yet, because `
          + `${still === 1 ? 'it does' : 'they do'} not open or ${still === 1 ? 'is' : 'are'} too large. The rest are done.`)
      }, (e: unknown) => setError(`Some records are not encrypted yet: ${message(e)}`))
    }
  }
  const enter = async (s: AppVault, who: Unlocked) => {
    const key = await openAppVault(s, who)
    setState(s)
    setOpen(key)
    catchUp(s, key)
  }
  const setUp = () => run('setup', async () => {
    const who = await unlock()
    await enter(await setUpAppVault(ref, state!, who), who)
  })
  const unlockIt = () => run('unlock', async () => {
    const who = await unlock()
    await enter(await getAppVault(workspace, app.key), who)
  })
  const approve = () => run('approve', async () => {
    await unlock()
    const s = await approveVersion(ref, state!, open!, app.live_version)
    setState(s)
    setOpen({ ...open!, approvedVersion: app.live_version })
  })
  const admit = (w: Waiting) => run(`let-${w.target}`, async () => {
    const who = await unlock()
    const s = await letIn(ref, await getAppVault(workspace, app.key), w, who, confirm)
    if (s) setState(s)
  })
  const change = () => run('change', async () => {
    const who = await unlock()
    const s = await changeAppKey(ref, await getAppVault(workspace, app.key), who, confirm)
    if (s) await enter(s, who)
  })

  const prompts = <>{unlockPrompt}{trustPrompt}</>
  const problem = error && <p className="m-0 text-sm text-destructive" data-testid="app-key-error">{error}</p>
  const card = (title: string, body: ReactNode, action?: ReactNode) => (
    <section className="mx-auto max-w-xl space-y-3 rounded-lg border border-border bg-card p-5 text-sm" data-testid="app-key-gate">
      <h2 className="m-0 text-base font-semibold text-foreground">{title}</h2>
      {body}
      {action && <div className="flex flex-wrap gap-2">{action}</div>}
      {problem}
      {prompts}
    </section>
  )

  if (!state) return { appKey: null, bar: null, gate: error ? card(app.name, null, <Button onClick={() => void load()}>Try again</Button>) : <Loading rows={3} /> }

  if (state.zk.kv === 0) {
    return { appKey: null, bar: null, gate: card(`Set up encryption for ${app.name}`, <>
      <p className="m-0">
        This app’s data is encrypted in your browser before it is saved. Canopy stores it and cannot read it, and nor can
        a workspace admin or an agent.
      </p>
      <p className="m-0">
        You will hold the first key. Anyone else with access to the app waits until you let them in here. If everyone
        who holds the key loses their passkey and recovery code, the data cannot be recovered.
      </p>
    </>, <Button onClick={setUp} disabled={!!busy} data-testid="app-key-setup">{busy ? 'Setting up…' : 'Set up encryption'}</Button>) }
  }

  const holders = state.zk.wraps.filter((w) => w.kind === 'member' && w.kv === state.zk.kv && w.target !== me)
    .map((w) => w.label).filter(Boolean)
  if (!holdsKey(state, me)) {
    const ready = state.zk.pending.some((p) => p.kind === 'member' && p.target === me && p.public_jwk)
    return { appKey: null, bar: null, gate: ready
      ? card('Waiting to be let in', <p className="m-0">
          This app’s data is encrypted, and someone who holds its key has to let you in. Ask {holders.join(' or ') || 'one of them'} to
          open the app and press “Let them in” next to your name. They will check your key’s fingerprint with you: it is
          in <Link className="underline" to="/settings#vault-key">Settings → Security</Link>.
        </p>, <Button variant="outline" onClick={() => void load()} data-testid="app-key-recheck">Check again</Button>)
      : card('Set up your vault key first', <p className="m-0">
          This app’s data is encrypted, and your own vault key is what opens it. Create one
          in <Link className="underline" to="/settings#vault-key">Settings → Security</Link>, then come back here.
        </p>, <Button variant="outline" onClick={() => void load()}>Check again</Button>) }
  }

  if (!open) {
    return { appKey: null, bar: null, gate: card(`Unlock ${app.name}`,
      <p className="m-0">This app’s data is encrypted. Your passkey opens it in this browser; Canopy cannot.</p>,
      <Button onClick={unlockIt} disabled={!!busy} data-testid="app-key-unlock">{busy ? 'Unlocking…' : 'Unlock'}</Button>) }
  }

  // The page's code is `app`'s; approve exactly that version, never a later one this page has not loaded.
  if (state.version.number !== app.live_version) {
    return { appKey: null, bar: null, gate: card('The app was just updated', <p className="m-0">Load the new version to go on.</p>,
      <Button onClick={() => { void load(); onStaleApp() }}>Load it</Button>) }
  }
  if (open.approvedVersion !== app.live_version) {
    const v = state.version
    return { appKey: null, bar: null, gate: card(`Version ${v.number} is new`, <>
      <p className="m-0">
        {v.published_by || 'Someone'} published a new version of {app.name}{v.published_at ? ` on ${new Date(v.published_at).toLocaleString()}` : ''}. Its
        code will see the unencrypted data, so check that you expected it.
      </p>
      {v.note && <p className="m-0 border-l-2 border-border pl-3 text-foreground-secondary">{v.note}</p>}
      {v.reach_changes.length > 0 && <ul className="m-0 list-disc pl-5">{v.reach_changes.map((c) => <li key={c}>{c}</li>)}</ul>}
    </>, <Button onClick={approve} disabled={!!busy} data-testid="app-key-approve">{busy ? 'Saving…' : `Use version ${v.number}`}</Button>) }
  }

  const waiting = waitingFor(state, me)
  const bar = (
    <div className="mb-3 space-y-2 text-xs" data-testid="app-key-bar">
      <div className="flex flex-wrap items-center justify-between gap-2 text-muted-foreground">
        <span data-testid="app-key-status">
          {left ? `Encrypting ${left} older record${left === 1 ? '' : 's'}…`
            : `Encrypted. Opens for you${holders.length ? ` and ${holders.join(', ')}` : ' only'}.`}
        </span>
        <span className="flex gap-2">
          <Button size="sm" variant="ghost" onClick={change} disabled={!!busy} data-testid="app-key-change">
            {busy === 'change' ? 'Changing…' : 'Change the key'}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setOpen(null)} data-testid="app-key-lock">Lock</Button>
        </span>
      </div>
      {state.zk.rotation_recommended && (
        <p className="m-0 rounded-md border border-warning/40 bg-warning/10 p-2 text-sm text-foreground" data-testid="app-key-rotate">
          Someone who held this app’s key no longer has access to the app. Change the key so theirs opens nothing.
        </p>
      )}
      {waiting.map((w) => (
        <div key={w.target} className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-card p-2 text-sm"
             data-testid="app-key-waiting">
          <span><b>{w.email}</b> has access to this app and is waiting for its key.</span>
          <Button size="sm" onClick={() => admit(w)} disabled={!!busy}>{busy === `let-${w.target}` ? 'Letting them in…' : 'Let them in'}</Button>
        </div>
      ))}
      {problem}
      {prompts}
    </div>
  )
  return { appKey: open, gate: null, bar }
}

function message(e: unknown): string {
  if (e instanceof Error && e.name === 'NotAllowedError') return 'The passkey prompt was dismissed. Try again when you are ready.'
  return e instanceof Error ? e.message : String(e)
}
