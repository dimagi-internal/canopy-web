import { useEffect, useRef, useState, type JSX } from 'react'
import { Search } from 'lucide-react'
import { cn } from '@/lib/utils'

/**
 * THE box that searches or narrows a list by words: a magnifier, one height, one width. Use it above any list; a
 * box that picks one thing from many (an agent, a person) is a picker, not this.
 *
 * `delay` waits that long after the last key before it tells the page, for a list the server searches: Enter tells it
 * at once, and Escape goes back to what was last searched for.
 */
export function SearchBox({ label, value, onChange, placeholder = 'Search', delay = 0, onEnter, className }: {
  /** What it searches, for a screen reader: "Search tasks". */
  label: string
  value: string
  onChange: (value: string) => void
  /** What to type, when that is not plain: "Name, email or role". */
  placeholder?: string
  delay?: number
  /** Enter, where the list has a first answer to take. */
  onEnter?: () => void
  /** Its width, where the usual one does not fit. */
  className?: string
}): JSX.Element {
  const [draft, setDraft] = useState(value)
  const latest = useRef(onChange)
  latest.current = onChange
  useEffect(() => setDraft(value), [value])
  useEffect(() => {
    if (!delay || draft === value) return
    const t = setTimeout(() => latest.current(draft.trim()), delay)
    return () => clearTimeout(t)
  }, [delay, draft, value])
  return (
    <span className={cn('relative inline-block w-full sm:w-64', className)}>
      <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
      <input
        type="search"
        value={delay ? draft : value}
        onChange={(e) => (delay ? setDraft(e.target.value) : onChange(e.target.value))}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && delay) latest.current(draft.trim())
          if (e.key === 'Enter') onEnter?.()
          if (delay && e.key === 'Escape') setDraft(value)
        }}
        placeholder={placeholder}
        aria-label={label}
        className="w-full pl-8 pr-2"
      />
    </span>
  )
}
