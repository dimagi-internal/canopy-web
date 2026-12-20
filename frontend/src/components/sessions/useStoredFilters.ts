import { useEffect, useState } from 'react'
import { DEFAULT_FILTERS, IDE_STATES, type IdeFilters, type IdeState } from '@/pages/ide/ideTree'

/** The saved state toggles that still name a state: a filter saved before the states
 *  became whose-move (running / input / held / idle) keeps none of those. */
function knownStates(saved: unknown): Partial<Record<IdeState, boolean>> {
  if (!saved || typeof saved !== 'object') return {}
  const out: Partial<Record<IdeState, boolean>> = {}
  for (const k of IDE_STATES) {
    const v = (saved as Record<string, unknown>)[k]
    if (typeof v === 'boolean') out[k] = v
  }
  return out
}

/** Saved filters merged over the defaults, so a facet added later (or a corrupt
 *  entry) never leaves a field undefined. The search text is never saved. */
export function mergeFilters(saved: Partial<IdeFilters> | null | undefined): IdeFilters {
  const p = saved ?? {}
  return {
    ...DEFAULT_FILTERS,
    ...p,
    hiddenRunners: Array.isArray(p.hiddenRunners) ? p.hiddenRunners : [],
    hiddenSources: Array.isArray(p.hiddenSources) ? p.hiddenSources : [],
    states: { ...DEFAULT_FILTERS.states, ...knownStates(p.states) },
    unseenOnly: p.unseenOnly === true,
    sort: p.sort === 'yours-first' ? 'yours-first' : 'activity',
    modes: { ...DEFAULT_FILTERS.modes, ...p.modes },
    query: '',
  }
}

/** A surface's session filters, kept per viewer in localStorage under `key`
 *  (best-effort: storage can be missing or throw, as in a private window). */
export function useStoredFilters(key: string) {
  const [filters, setFilters] = useState<IdeFilters>(() => {
    try {
      const raw = window.localStorage.getItem(key)
      return mergeFilters(raw ? (JSON.parse(raw) as Partial<IdeFilters>) : null)
    } catch {
      return mergeFilters(null)
    }
  })
  useEffect(() => {
    try {
      window.localStorage.setItem(key, JSON.stringify({ ...filters, query: undefined }))
    } catch {
      /* the filters still work for this visit */
    }
  }, [key, filters])
  return [filters, setFilters] as const
}
