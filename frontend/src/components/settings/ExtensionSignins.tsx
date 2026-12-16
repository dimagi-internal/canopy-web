import { useCallback, useEffect, useState } from 'react'
import type { BrowserHomeApp } from '@/api/workspaceApps'
import { myExtension } from '@/connections/credentialSource'
import { BrowserError } from '@/ext/extensionBridge'
import type { ExtensionClient, ProviderStatus, SigninStatus } from '@/ext/extensionClient'

/** A provider canopy-web lets a person sign in to in the browser (`browser_signins` on their choices). */
export interface BrowserSignin { provider: string; title: string }

/** Where the extension is installed from: its store page, by the first id this canopy talks to. */
export function installUrl(ids: readonly string[]): string | null {
  return ids[0] ? `https://chromewebstore.google.com/detail/${ids[0]}` : null
}

/** "Google and Salesforce": the providers' titles as canopy-web names them, in the app's order. */
export function titlesOf(providers: readonly string[], signins: readonly BrowserSignin[]): string {
  const names = providers.map((p) => signins.find((s) => s.provider === p)?.title ?? p)
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

/** One provider's state, said the same way everywhere. */
export function stateOf(provider: string, status: SigninStatus | null, notSetUp: ReadonlySet<string> = new Set()): string {
  if (!status) return 'extension not on this computer'
  const row = status[provider]
  if (!row) return 'not in the extension yet'
  if (notSetUp.has(provider)) return "not set up in the extension yet"
  return row.signedIn ? `signed in${row.account ? ` as ${row.account}` : ''}` : 'not signed in'
}

/** "Sales uses Google and Salesforce: Google signed in as …, Salesforce not signed in." The logins an app needs
 * are the providers it calls (`declarations.providers_for` on canopy-web, `providers` on the app's listing). */
export function AppUses({ name, providers, signins, status }: {
  name: string; providers: readonly string[]; signins: readonly BrowserSignin[]; status: SigninStatus | null
}) {
  const held = providers.filter((p) => signins.some((s) => s.provider === p))
  if (!held.length) return null
  return (
    <p className="text-[12px] text-muted-foreground" data-testid="app-uses">
      <span className="text-foreground">{name}</span> uses {titlesOf(held, signins)}:{' '}
      {held.map((p) => `${titlesOf([p], signins)} ${stateOf(p, status)}`).join(', ')}.
    </p>
  )
}

type State = { kind: 'loading' } | { kind: 'absent' } | { kind: 'ready'; status: SigninStatus }

/**
 * "Your apps on this computer" with the extension chosen: one row per provider that canopy-web lets a person sign
 * in to in the browser AND the Dimagi Canopy extension on THIS computer announces (`ext/extensionClient.ts`), with
 * Sign in / Sign out, then which of the person's apps use which. canopy-web holds none of it. A provider the
 * extension answers `not_configured` for shows as not signed in, and says so. No row is particular to a provider.
 * `readOnly` (Settings, where the choice is only shown): the same rows without the buttons.
 */
export function ExtensionSignins({ client = myExtension, readOnly = false, extensionIds = [], signins = [], apps = [] }: {
  client?: ExtensionClient
  readOnly?: boolean
  extensionIds?: readonly string[]
  signins?: readonly BrowserSignin[]
  apps?: readonly BrowserHomeApp[]
}) {
  const [state, setState] = useState<State>({ kind: 'loading' })
  const [busy, setBusy] = useState<string | null>(null)
  const [notSetUp, setNotSetUp] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState('')

  const load = useCallback(() => {
    client.signinStatus().then((status) => setState({ kind: 'ready', status }), () => setState({ kind: 'absent' }))
  }, [client])
  useEffect(load, [load])

  const act = (s: BrowserSignin, row: ProviderStatus) => {
    setBusy(s.provider)
    setError('')
    const done = row.signedIn ? client.signOut(s.provider) : client.signIn(s.provider)
    done.then(
      (next) => setState((st) => (st.kind === 'ready' ? { kind: 'ready', status: { ...st.status, [s.provider]: next } } : st)),
      (e) => {
        const code = e instanceof BrowserError ? e.code : ''
        if (code === 'not_configured') setNotSetUp((n) => new Set([...n, s.provider]))
        else if (code !== 'cancelled') setError(`${s.title}: ${e instanceof Error ? e.message : 'that did not work.'}`)
      },
    ).finally(() => setBusy(null))
  }

  const status = state.kind === 'ready' ? state.status : null
  const uses = apps.filter((a) => (a.providers ?? []).length)
  const usesList = uses.length > 0 && (
    <div className="space-y-0.5 pt-1">
      {uses.map((a) => (
        <AppUses key={`${a.workspace}/${a.app_key}`} name={a.app_name} providers={a.providers ?? []} signins={signins}
          status={status} />
      ))}
    </div>
  )

  if (state.kind === 'loading') {
    return <p className="ml-6 text-[12px] text-muted-foreground">Asking the extension on this computer…</p>
  }
  if (state.kind === 'absent') {
    const url = installUrl(extensionIds)
    return (
      <div className="ml-6 text-[12px] text-muted-foreground" data-testid="extension-absent">
        The Dimagi Canopy extension isn't on this computer, so your apps here use canopy-web's way (Allow when
        asked).{' '}
        {url && <a href={url} target="_blank" rel="noreferrer" className="underline">Install the extension</a>}
        {url && ', then '}
        <button type="button" onClick={load} className="underline">check again</button>.
        {usesList}
      </div>
    )
  }
  const rows = signins.filter((s) => state.status[s.provider])
  return (
    <div className="ml-6 space-y-1.5" data-testid="extension-signins">
      {error && <p className="text-[12px] text-destructive">{error}</p>}
      {rows.length === 0 && (
        <p className="text-[12px] text-muted-foreground">The extension on this computer has no sign-in canopy-web takes yet.</p>
      )}
      {rows.map((s) => {
        const row = state.status[s.provider]
        const unset = notSetUp.has(s.provider)
        return (
          <div key={s.provider} className="flex items-center justify-between gap-2 text-[13px]">
            <span className="text-foreground">
              {s.title}:{' '}
              {unset
                ? <span className="text-muted-foreground">not signed in. {s.title} sign-in isn't set up in the extension yet, so {s.title} calls from here fail until it is; choose Through canopy-web meanwhile.</span>
                : row.signedIn ? <>signed in as {row.account || 'your account'}</>
                  : <span className="text-muted-foreground">not signed in</span>}
            </span>
            {!unset && !readOnly && (
              <button type="button" disabled={busy !== null} onClick={() => act(s, row)}
                className="rounded-md border border-border px-2 py-0.5 text-[12px] text-foreground hover:bg-muted disabled:opacity-50">
                {busy === s.provider ? (row.signedIn ? 'Signing out…' : 'Waiting for sign-in…') : row.signedIn ? 'Sign out' : 'Sign in'}
              </button>
            )}
          </div>
        )
      })}
      {usesList}
    </div>
  )
}
