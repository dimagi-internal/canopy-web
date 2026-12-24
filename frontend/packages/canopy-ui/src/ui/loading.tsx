import type { ComponentProps, JSX } from 'react'

import { cn } from '../lib/cn'

const WIDTHS = ['w-full', 'w-11/12', 'w-4/5', 'w-full', 'w-2/3']

/**
 * Content is on its way. Use it wherever a page, a section or a panel waits for its first data.
 * The bars hold the space the content will take; a screen reader hears `label` once. `inline` is
 * the words alone, for a spot inside a line. A button that is busy changes its own label instead.
 */
export function Loading({ label = 'Loading…', rows = 3, inline = false, className, ...rest }: {
  /** Say what is loading when it is not obvious from the place. */
  label?: string
  /** About as many lines as the content will take: 1 or 2 in a panel, more for a page. */
  rows?: number
  inline?: boolean
} & Omit<ComponentProps<'div'>, 'children' | 'role'>): JSX.Element {
  if (inline) return <span role="status" className={cn('text-[13px] text-muted-foreground', className)} {...rest}>{label}</span>
  return (
    <div role="status" aria-busy="true" className={cn('space-y-2 py-1', className)} {...rest}>
      <span className="sr-only">{label}</span>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} aria-hidden="true" className={cn('h-4 rounded bg-muted motion-safe:animate-pulse', WIDTHS[i % WIDTHS.length])} />
      ))}
    </div>
  )
}
