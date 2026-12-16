import { useEffect, useState } from 'react'

import { errorText } from '@/api/problem'
import { getEntryChildren, setEntryChildren, type AccountMenuEntry, type MenuEntryChildren } from '@/api/accountMenu'
import { setAccountMenu } from '@/components/AppLayout/accountMenuStore'

/**
 * Choose what shows under an entry of the account menu, whatever the entry: an app's pages, an assistant's agents.
 * The one control for every entry, in the menu itself and in Settings → Personal menu. The ones kept now come first,
 * in their order; "Show all" goes back to everything the entry offers.
 */
export function ChooseChildren({ entry, onDone }: { entry: AccountMenuEntry; onDone: () => void }) {
  const [all, setAll] = useState<MenuEntryChildren['children'] | null>(null)
  const [picked, setPicked] = useState<string[]>(() => (entry.chosen ? entry.children.map((c) => c.id) : []))
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let live = true
    getEntryChildren(entry.id)
      .then((r) => { if (live) setAll(r.children) })
      .catch((e: unknown) => { if (live) setError(errorText(e, 'Failed to load what it offers')) })
    return () => { live = false }
  }, [entry.id])

  const order = new Map(picked.map((id, i) => [id, i]))
  const shown = [...(all ?? [])].sort((a, b) => (order.get(a.id) ?? 1e9) - (order.get(b.id) ?? 1e9))

  function toggle(id: string) {
    setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id]))
  }

  async function save(ids: string[] | null) {
    setBusy(true)
    setError(null)
    try {
      setAccountMenu(await setEntryChildren(entry.id, ids))
      onDone()
    } catch (e) {
      setError(errorText(e, 'Failed to save what shows under it'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="pb-2 pl-6 pr-3" data-testid="choose-children">
      <div className="py-1 text-xs text-muted-foreground">
        {picked.length ? `Showing ${picked.length}` : `Showing everything ${entry.label} offers`}
      </div>
      {all === null && !error && <div className="py-1 text-xs text-muted-foreground">Loading…</div>}
      <div className="max-h-64 overflow-y-auto">
        {shown.map((c) => (
          <label key={c.id} className="flex min-h-9 cursor-pointer items-center gap-2 text-sm text-foreground-secondary">
            <input type="checkbox" checked={picked.includes(c.id)} disabled={busy} onChange={() => toggle(c.id)} />
            <span className="truncate">{c.label}</span>
          </label>
        ))}
      </div>
      {error && <div role="alert" className="py-1 text-xs text-destructive">{error}</div>}
      <div className="mt-1 flex items-center gap-2">
        <button type="button" disabled={busy} onClick={() => void save(picked.length ? picked : null)}
          className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50">
          Save
        </button>
        <button type="button" disabled={busy} onClick={onDone} className="px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
          Cancel
        </button>
        {entry.chosen && (
          <button type="button" disabled={busy} onClick={() => void save(null)}
            className="ml-auto px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
            Show all
          </button>
        )}
      </div>
    </div>
  )
}
