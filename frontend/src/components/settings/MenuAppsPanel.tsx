import { useEffect, useState } from 'react'

import { addWorkspaceAppToMenu, listMenuWorkspaceApps, removeWorkspaceAppFromMenu, type MenuWorkspaceApp } from '@/api/localApps'
import { setAppMenu } from '@/components/AppLayout/appMenuStore'

/** Settings → Your menu: add any workspace app you can open, from any of your workspaces, to the menu behind your
 *  picture, beside what your local apps add (Voice assistant and the like, turned on in each app's own settings).
 *  An app with more than one page opens there to list them. Yours alone. */
export function MenuAppsPanel() {
  const [apps, setApps] = useState<MenuWorkspaceApp[] | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    listMenuWorkspaceApps().then(setApps, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }, [])

  const toggle = (a: MenuWorkspaceApp) => {
    const id = `${a.workspace}/${a.key}`
    setBusy(id)
    setError('')
    ;(a.in_menu ? removeWorkspaceAppFromMenu : addWorkspaceAppToMenu)(a.workspace, a.key)
      .then((menu) => {
        setAppMenu(menu)
        setApps((all) => (all ?? []).map((x) => (x === a ? { ...x, in_menu: !a.in_menu } : x)))
      }, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(null))
  }

  const workspaces = [...new Set((apps ?? []).map((a) => a.workspace_name))]
  return (
    <div id="menu-apps" className="rounded-xl border border-border bg-card p-5 space-y-3" data-testid="settings-menu-apps">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Your menu</h2>
        <p className="text-[12px] text-muted-foreground">
          Apps you add here sit in the menu behind your picture, one tap from any page, beside what your
          local apps add. An app with several pages opens there to list them. Only you see your menu.
        </p>
      </div>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {apps === null && !error && <div className="h-10 animate-pulse rounded-lg bg-muted" />}
      {apps !== null && apps.length === 0 && (
        <p className="text-[12px] text-muted-foreground">None of your workspaces has an app you can open yet.</p>
      )}
      {workspaces.map((w) => (
        <div key={w}>
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">{w}</div>
          {(apps ?? []).filter((a) => a.workspace_name === w).map((a) => (
            <label key={`${a.workspace}/${a.key}`} className="flex cursor-pointer items-center gap-2 py-1 text-sm text-foreground">
              <input type="checkbox" className="h-3.5 w-3.5 accent-primary" checked={a.in_menu}
                     disabled={busy === `${a.workspace}/${a.key}`} onChange={() => toggle(a)}
                     aria-label={`${a.name} (${w}) in my menu`} />
              {a.name}
            </label>
          ))}
        </div>
      ))}
    </div>
  )
}
