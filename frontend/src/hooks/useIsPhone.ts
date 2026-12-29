import { useEffect, useState } from 'react'

/** Below Tailwind's `md` (768px): the width where rails stack over the main column. */
const PHONE = '(max-width: 767.98px)'
/** Below Tailwind's `lg` (1024px): beside a rail, the main column is still too narrow for a wide table. */
const NARROW = '(max-width: 1023.98px)'

function matches(query: string): boolean {
  return typeof window !== 'undefined' && !!window.matchMedia?.(query).matches
}

function useMatches(query: string): boolean {
  const [on, setOn] = useState(() => matches(query))
  useEffect(() => {
    const mq = window.matchMedia?.(query)
    if (!mq) return
    const update = () => setOn(mq.matches)
    update()
    mq.addEventListener('change', update)
    return () => mq.removeEventListener('change', update)
  }, [query])
  return on
}

/** Whether the screen is a phone's, following rotation and resizes. */
export const useIsPhone = (): boolean => useMatches(PHONE)

/** Whether a page with a side menu is too narrow for a table with buttons in its rows. */
export const useIsNarrow = (): boolean => useMatches(NARROW)
