import { useEffect, useState } from 'react'

/** Below Tailwind's `md` (768px): the width where rails stack over the main column. */
const QUERY = '(max-width: 767.98px)'

function matches(): boolean {
  return typeof window !== 'undefined' && !!window.matchMedia?.(QUERY).matches
}

/** Whether the screen is a phone's, following rotation and resizes. */
export function useIsPhone(): boolean {
  const [phone, setPhone] = useState(matches)
  useEffect(() => {
    const mq = window.matchMedia?.(QUERY)
    if (!mq) return
    const on = () => setPhone(mq.matches)
    on()
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])
  return phone
}
