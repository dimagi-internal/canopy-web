import { useEffect, useState } from 'react'
import { ArrowDown, ArrowUp } from 'lucide-react'

import {
  addAppToMenu, listAddableApps, removeAppFromMenu, setAccountMenuOrder, type AccountMenu, type AddableApp,
} from '@/api/accountMenu'
import { refreshAccountMenu, setAccountMenu, useAccountMenu } from '@/components/AppLayout/accountMenuStore'

const ICON = 'inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted disabled:opacity-30'

/** Settings → Your menu: the menu behind your picture (`docs/architecture/account-menu.md`). Arrange what is in it,
 *  whatever app added it, and add any workspace app you can open, from any of your workspaces. A local app's items
 *  are turned on in that app's own settings. Yours alone. */
export function MenuAppsPanel() {
  const menu = useAccountMenu()
  const [apps, setApps] = useState<AddableApp[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => { if (menu === null) void refreshAccountMenu() }, [menu])
  useEffect(() => {
    listAddableApps().then(setApps, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }, [])

  const change = (call: () => Promise<AccountMenu>, after?: () => void) => {
    setBusy(true)
    setError('')
    call()
      .then((m) => { setAccountMenu(m); after?.() }, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false))
  }

  const items = menu?.items ?? []
  const move = (from: number, to: number) => {
    const ids = items.map((e) => e.id)
    const [id] = ids.splice(from, 1)
    ids.splice(to, 0, id)
    change(() => setAccountMenuOrder(ids))
  }
  const toggle = (a: AddableApp) => change(
    () => (a.in_menu ? removeAppFromMenu : addAppToMenu)(a.workspace, a.key),
    () => setApps((all) => (all ?? []).map((x) => (x === a ? { ...x, in_menu: !a.in_menu } : x))),
  )

  const workspaces = [...new Set((apps ?? []).map((a) => a.workspace_name))]
  return (
    <div id="menu-apps" className="rounded-xl border border-border bg-card p-5 space-y-4" data-testid="settings-menu-apps">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Your menu</h2>
        <p className="text-[12px] text-muted-foreground">
          What sits in the menu behind your picture, one tap from any page. Your local apps add their own items
          (turn them on in each app&apos;s settings); add any workspace app below. An app with several pages opens
          there to list them. Only you see your menu.
        </p>
      </div>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}

      <div>
        <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">In your menu</div>
        {menu === null && <div className="h-8 animate-pulse rounded-lg bg-muted" />}
        {menu !== null && items.length === 0 && (
          <p className="text-[12px] text-muted-foreground">Nothing yet. Add an app below.</p>
        )}
        <ol className="divide-y divide-border" aria-label="Your menu, in order">
          {items.map((e, i) => (
            <li key={e.id} className="flex items-center gap-2 py-1 text-sm text-foreground">
              <span className="min-w-0 flex-1 truncate">
                {e.label}
                <span className="ml-1.5 text-xs text-muted-foreground">{e.workspace_name || e.source}</span>
              </span>
              <button type="button" className={ICON} disabled={busy || i === 0} onClick={() => move(i, i - 1)}
                      aria-label={`Move ${e.label} up`}>
                <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
              <button type="button" className={ICON} disabled={busy || i === items.length - 1}
                      onClick={() => move(i, i + 1)} aria-label={`Move ${e.label} down`}>
                <ArrowDown className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </li>
          ))}
        </ol>
      </div>

      <div>
        <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Add an app</div>
        {apps === null && !error && <div className="h-8 animate-pulse rounded-lg bg-muted" />}
        {apps !== null && apps.length === 0 && (
          <p className="text-[12px] text-muted-foreground">None of your workspaces has an app you can open yet.</p>
        )}
        {workspaces.map((w) => (
          <div key={w} className="mb-2">
            <div className="text-xs text-muted-foreground">{w}</div>
            {(apps ?? []).filter((a) => a.workspace_name === w).map((a) => (
              <label key={`${a.workspace}/${a.key}`} className="flex cursor-pointer items-center gap-2 py-1 text-sm text-foreground">
                <input type="checkbox" className="h-3.5 w-3.5 accent-primary" checked={a.in_menu} disabled={busy}
                       onChange={() => toggle(a)} aria-label={`${a.name} (${w}) in my menu`} />
                {a.name}
              </label>
            ))}
          </div>
        ))}
      </div>
    </div>
  )
}
