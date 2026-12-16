import { useCallback, useEffect, useState } from 'react'
import type { BrowserHomeApp } from '@/api/workspaceApps'
import type { BrowserSigninChoice } from '@/connections/choices'
import { myExtension } from '@/connections/credentialSource'
import { BrowserError } from '@/ext/extensionBridge'
import type { ExtensionClient, ProviderStatus, SigninStatus } from '@/ext/extensionClient'

/** A provider canopy-web lets a person sign in to in the browser (`browser_signins` on their choices). */
export type BrowserSignin = BrowserSigninChoice

/** The account a signed-in row names, when it is not the one it must be (`must_be`): else null. */
export function otherAccount(s: BrowserSignin, row: ProviderStatus): string | null {
  const account = (row.account ?? '').trim().toLowerCase()
  if (!row.signedIn || !s.must_be || !account) return null
  return account === s.must_be.toLowerCase() ? null : account
}

/** Where the extension is installed from: its store page, by the first id this canopy talks to. */
export function installUrl(ids: readonly string[]): string | null {
  return ids[0] ? `https://chromewebstore.google.com/detail/${ids[0]}` : null
}

/** "Google and Salesforce": the providers' titles as canopy-web names them, in the app's order. */
export function titlesOf(providers: readonly string[], signins: readonly BrowserSignin[]): string {
  const names = providers.map((p) => signins.find((s) => s.provider === p)?.title ?? p)
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

type State = { kind: 'loading' } | { kind: 'absent' } | { kind: 'ready'; status: SigninStatus }

/**
 * "Your apps on this computer" with the extension chosen: one row per provider that canopy-web lets a person sign
 * in to in the browser AND the Dimagi Canopy extension on THIS computer announces (`ext/extensionClient.ts`), with
 * Sign in / Sign out and which of the person's apps use it ("Used by Sales"). canopy-web holds none of it. A sign-in
 * left open in its window keeps only its own row waiting ("Stop waiting" gives the button back). A provider the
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
  // Rows waiting on the extension. Per row: a sign-in left open in another window never locks the others.
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set())
  const [notSetUp, setNotSetUp] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState('')

  const load = useCallback(() => {
    client.signinStatus().then((status) => setState({ kind: 'ready', status }), () => setState({ kind: 'absent' }))
  }, [client])
  useEffect(load, [load])

  const settle = (provider: string) => setBusy((b) => { const n = new Set(b); n.delete(provider); return n })
  const act = (s: BrowserSignin, row: ProviderStatus) => {
    setBusy((b) => new Set([...b, s.provider]))
    setError('')
    const done = row.signedIn ? client.signOut(s.provider) : client.signIn(s.provider)
    done.then(
      (next) => setState((st) => (st.kind === 'ready' ? { kind: 'ready', status: { ...st.status, [s.provider]: next } } : st)),
      (e) => {
        const code = e instanceof BrowserError ? e.code : ''
        if (code === 'not_configured') setNotSetUp((n) => new Set([...n, s.provider]))
        else if (code !== 'cancelled') setError(`${s.title}: ${e instanceof Error ? e.message : 'that did not work.'}`)
      },
    ).finally(() => settle(s.provider))
  }

  /** "Used by Sales": the apps that call this provider (`providers` on each app's listing). */
  const usedBy = (provider: string) =>
    apps.filter((a) => (a.providers ?? []).includes(provider)).map((a) => a.app_name)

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
        const waiting = busy.has(s.provider)
        const users = usedBy(s.provider)
        const other = unset ? null : otherAccount(s, row)
        return (
          <div key={s.provider} className="flex items-start justify-between gap-3 text-[13px]" data-testid={`signin-${s.provider}`}>
            <div className="min-w-0 flex-1">
              <div className="text-foreground">
                {s.title}{' '}
                {unset
                  ? <span className="text-muted-foreground">· not set up in the extension yet</span>
                  : row.signedIn
                    ? <span className="text-muted-foreground">· signed in</span>
                    : <span className="text-muted-foreground">· not signed in</span>}
              </div>
              {row.signedIn && !unset && (
                <div className="truncate text-[12px] text-muted-foreground" title={row.account}>{row.account || 'your account'}</div>
              )}
              {other && (
                <div className="text-[12px] text-destructive" data-testid={`signin-${s.provider}-other-account`}>
                  This is {other}, not your account ({s.must_be}), so your apps can't use it. {s.switch_account}
                </div>
              )}
              {unset && (
                <div className="text-[12px] text-muted-foreground">
                  Until it is, {s.title} calls from here fail; choose Through canopy-web meanwhile.
                </div>
              )}
              {users.length > 0 && (
                <div className="text-[12px] text-muted-foreground">Used by {titlesOf(users, [])}</div>
              )}
              {waiting && !row.signedIn && (
                <div className="text-[12px] text-muted-foreground">
                  Finish signing in to {s.title} in the window that opened.{' '}
                  <button type="button" onClick={() => settle(s.provider)} className="underline">Stop waiting</button>
                </div>
              )}
            </div>
            {!unset && !readOnly && (
              <button type="button" disabled={waiting} onClick={() => act(s, row)}
                aria-label={`${row.signedIn ? 'Sign out of' : 'Sign in to'} ${s.title}`}
                className="shrink-0 whitespace-nowrap rounded-md border border-border px-2 py-0.5 text-[12px] text-foreground hover:bg-muted disabled:opacity-50">
                {waiting ? (row.signedIn ? 'Signing out…' : 'Signing in…') : row.signedIn ? 'Sign out' : 'Sign in'}
              </button>
            )}
          </div>
        )
      })}
    </div>
  )
}
