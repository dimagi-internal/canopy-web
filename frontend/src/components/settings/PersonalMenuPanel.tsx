import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowDown, ArrowUp, X } from 'lucide-react'
import { Button } from 'canopy-ui/ui'

import {
  listMenuAvailable, putInMenu, setAccountMenuOrder, takeOutOfMenu,
  type AccountMenu, type AccountMenuEntry, type MenuAvailable,
} from '@/api/accountMenu'
import { ChooseAgents } from '@/components/accountMenu/ChooseAgents'
import { refreshAccountMenu, setAccountMenu, useAccountMenu } from '@/components/AppLayout/accountMenuStore'

const ICON = 'inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-30'
const CARD = 'rounded-xl border border-border bg-card p-5'
const HEAD = 'text-sm font-semibold text-foreground'
const NOTE = 'text-[12px] text-muted-foreground'

/** What an entry is, in a few words, under its name. */
function describe(e: AccountMenuEntry): string {
  if (e.kind === 'workspace') {
    return e.pages.length ? `${e.workspace_name} · ${e.pages.length} pages` : e.workspace_name
  }
  if (e.pick === 'agent') {
    return `${e.source} · ${e.chosen ? `${e.agents.length} chosen agents` : 'every agent you can use'}`
  }
  return e.source
}

/**
 * Settings → Personal menu (`docs/architecture/account-menu.md`): the menu behind your picture. Above, what is in it,
 * in order, each entry with its own settings beside it (the agents Voice assistant lists; a local app's page for the
 * rest of its settings). Below, everything you could add, whichever app it comes from: your local apps' items and
 * every workspace app you can open, grouped by where it comes from.
 */
export function PersonalMenuPanel() {
  const menu = useAccountMenu()
  const [available, setAvailable] = useState<MenuAvailable[] | null>(null)
  const [choosing, setChoosing] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => { void refreshAccountMenu() }, [])
  const reloadAvailable = () =>
    listMenuAvailable().then(setAvailable, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  useEffect(() => { void reloadAvailable() }, [])

  const change = (call: () => Promise<AccountMenu>) => {
    setBusy(true)
    setError('')
    call()
      .then((m) => { setAccountMenu(m); return reloadAvailable() },
            (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false))
  }

  const items = menu?.items ?? []
  const move = (from: number, to: number) => {
    const ids = items.map((e) => e.id)
    const [id] = ids.splice(from, 1)
    ids.splice(to, 0, id)
    change(() => setAccountMenuOrder(ids))
  }

  const addable = (available ?? []).filter((a) => !a.in_menu)
  const groups = [...new Set(addable.map((a) => a.group))]

  return (
    <div className="space-y-5" id="menu-apps" data-testid="settings-personal-menu">
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}

      <section className={CARD} aria-labelledby="personal-menu-in">
        <h2 id="personal-menu-in" className={HEAD}>Your menu</h2>
        <p className={`${NOTE} mb-3`}>
          What opens when you click your picture, in this order, one tap from any page. Only you see it.
        </p>
        {menu === null && <div className="h-10 animate-pulse rounded-lg bg-muted" />}
        {menu !== null && items.length === 0 && <p className={NOTE}>Nothing yet. Add something below.</p>}
        <ol className="divide-y divide-border rounded-lg border border-border" aria-label="Your menu, in order">
          {items.map((e, i) => (
            <li key={e.id} className="px-3 py-2">
              <div className="flex items-center gap-1">
                <div className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium text-foreground">{e.label}</div>
                  <div className="truncate text-[12px] text-muted-foreground">{describe(e)}</div>
                </div>
                {e.pick === 'agent' && (
                  <Button size="sm" variant="ghost" disabled={busy} aria-expanded={choosing === e.id}
                          onClick={() => setChoosing(choosing === e.id ? null : e.id)}>
                    Agents
                  </Button>
                )}
                {e.kind === 'local' && e.settings_path && (
                  <Button size="sm" variant="ghost" render={<Link to={e.settings_path} />}>App settings</Button>
                )}
                <button type="button" className={ICON} disabled={busy || i === 0} onClick={() => move(i, i - 1)}
                        aria-label={`Move ${e.label} up`}>
                  <ArrowUp className="h-4 w-4" aria-hidden="true" />
                </button>
                <button type="button" className={ICON} disabled={busy || i === items.length - 1}
                        onClick={() => move(i, i + 1)} aria-label={`Move ${e.label} down`}>
                  <ArrowDown className="h-4 w-4" aria-hidden="true" />
                </button>
                <button type="button" className={ICON} disabled={busy} onClick={() => change(() => takeOutOfMenu(e.id))}
                        aria-label={`Take ${e.label} out of your menu`}>
                  <X className="h-4 w-4" aria-hidden="true" />
                </button>
              </div>
              {choosing === e.id && (
                <div className="mt-2 rounded-md border border-border">
                  <ChooseAgents entry={e} onDone={() => setChoosing(null)} />
                </div>
              )}
            </li>
          ))}
        </ol>
      </section>

      <section className={CARD} aria-labelledby="personal-menu-add">
        <h2 id="personal-menu-add" className={HEAD}>Add to your menu</h2>
        <p className={`${NOTE} mb-3`}>
          Anything your apps offer, from your computers and every workspace you are in. An app with several pages
          opens in the menu to list them, grouped as the app groups them.
        </p>
        {available === null && !error && <div className="h-10 animate-pulse rounded-lg bg-muted" />}
        {available !== null && addable.length === 0 && (
          <p className={NOTE}>Everything you can add is already in your menu.</p>
        )}
        <div className="space-y-4">
          {groups.map((g) => (
            <div key={g} role="group" aria-label={g}>
              <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">{g}</div>
              <ul className="divide-y divide-border rounded-lg border border-border">
                {addable.filter((a) => a.group === g).map((a) => (
                  <li key={a.id} className="flex items-center gap-2 px-3 py-2">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm text-foreground">{a.label}</div>
                      {a.source !== a.label && <div className="truncate text-[12px] text-muted-foreground">{a.source}</div>}
                    </div>
                    <Button size="sm" variant="outline" disabled={busy} onClick={() => change(() => putInMenu(a.id))}
                            aria-label={`Add ${a.label} to your menu`}>
                      Add
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      </section>
    </div>
  )
}
