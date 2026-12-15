import { useEffect, useState } from 'react'

import { errorText } from '@/api/problem'
import { getMenuAgents, setMenuAgents, type AccountMenuEntry, type MenuAgent } from '@/api/accountMenu'
import { setAccountMenu } from '@/components/AppLayout/accountMenuStore'

/** Most agents a menu item lists; the server holds the same limit. */
const MENU_MAX_AGENTS = 12
const agentRef = (a: { workspace: string; slug: string }) => `${a.workspace}/${a.slug}`

/** Tick the agents a menu item lists. The ones it lists now come first, in their order. */
export function ChooseAgents({ entry, onDone }: { entry: AccountMenuEntry; onDone: () => void }) {
  const [all, setAll] = useState<MenuAgent[] | null>(null)
  const [picked, setPicked] = useState<string[]>(() => (entry.chosen ? entry.agents.map(agentRef) : []))
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let live = true
    getMenuAgents()
      .then((agents) => { if (live) setAll(agents) })
      .catch((e: unknown) => { if (live) setError(errorText(e, 'Failed to load your agents')) })
    return () => { live = false }
  }, [])

  const order = new Map(picked.map((r, i) => [r, i]))
  const shown = [...(all ?? [])].sort((a, b) => (order.get(agentRef(a)) ?? 1e9) - (order.get(agentRef(b)) ?? 1e9))

  function toggle(ref: string) {
    setPicked((p) => (p.includes(ref) ? p.filter((r) => r !== ref) : [...p, ref]))
  }

  async function save(refs: string[]) {
    setBusy(true)
    setError(null)
    try {
      const agents = refs.map((r) => { const [workspace, slug] = r.split('/'); return { workspace, slug } })
      setAccountMenu(await setMenuAgents(entry, agents))
      onDone()
    } catch (e) {
      setError(errorText(e, 'Failed to save your agents'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="pb-2 pl-6 pr-3" data-testid="choose-agents">
      <div className="py-1 text-xs text-muted-foreground">
        {picked.length ? `Showing ${picked.length}` : 'Showing every agent you can use'}
      </div>
      {all === null && !error && <div className="py-1 text-xs text-muted-foreground">Loading…</div>}
      <div className="max-h-64 overflow-y-auto">
        {shown.map((agent) => {
          const ref = agentRef(agent)
          const on = picked.includes(ref)
          return (
            <label key={ref} className="flex min-h-9 cursor-pointer items-center gap-2 text-sm text-foreground-secondary">
              <input
                type="checkbox"
                checked={on}
                disabled={busy || (!on && picked.length >= MENU_MAX_AGENTS)}
                onChange={() => toggle(ref)}
              />
              <span className="truncate">{agent.name}</span>
            </label>
          )
        })}
      </div>
      {error && <div role="alert" className="py-1 text-xs text-destructive">{error}</div>}
      <div className="mt-1 flex items-center gap-2">
        <button type="button" disabled={busy} onClick={() => void save(picked)}
          className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50">
          Save
        </button>
        <button type="button" disabled={busy} onClick={onDone} className="px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
          Cancel
        </button>
        {entry.chosen && (
          <button type="button" disabled={busy} onClick={() => void save([])}
            className="ml-auto px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
            Show all
          </button>
        )}
      </div>
    </div>
  )
}
