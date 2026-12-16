import { useEffect, useState } from 'react'
import { ArrowDown, ArrowUp, X } from 'lucide-react'
import { Button } from 'canopy-ui/ui'

import {
  listMenuAvailable, putInMenu, setAccountMenuOrder, takeOutOfMenu,
  type AccountMenu, type AccountMenuEntry, type MenuAvailable,
} from '@/api/accountMenu'
import { ChooseChildren } from '@/components/accountMenu/ChooseChildren'
import { refreshAccountMenu, setAccountMenu, useAccountMenu } from '@/components/AppLayout/accountMenuStore'

const ICON = 'inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-30'
const CARD = 'rounded-xl border border-border bg-card p-5'
const HEAD = 'text-sm font-semibold text-foreground'
const NOTE = 'text-[12px] text-muted-foreground'

/** What an entry is, in a few words, under its name: where it comes from, and what shows under it. */
function describe(e: AccountMenuEntry): string {
  const from = e.source === e.label ? e.group : `${e.source} · ${e.group}`
  if (!e.choosable) return from
  return `${from} · ${e.chosen ? `${e.children.length} chosen` : `all ${e.children.length}`} under it`
}

/**
 * Settings → Personal menu (`docs/architecture/account-menu.md`): the menu behind your picture. Above, what is in it,
 * in order; every entry has the same controls, whatever app offered it: choose what shows under it, move it, take it
 * out. Below, everything you could add (canopy's apps, and every workspace app you can open), grouped by where it
 * comes from.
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
                {e.choosable && (
                  <Button size="sm" variant="ghost" disabled={busy} aria-expanded={choosing === e.id}
                          onClick={() => setChoosing(choosing === e.id ? null : e.id)}>
                    Choose…
                  </Button>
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
                  <ChooseChildren entry={e} onDone={() => setChoosing(null)} />
                </div>
              )}
            </li>
          ))}
        </ol>
      </section>

      <section className={CARD} aria-labelledby="personal-menu-add">
        <h2 id="personal-menu-add" className={HEAD}>Add to your menu</h2>
        <p className={`${NOTE} mb-3`}>
          Anything canopy&apos;s apps offer, and every app in every workspace you are in. Whatever shows under an
          entry (an app&apos;s pages, an assistant&apos;s agents) is yours to choose once it is in your menu.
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
