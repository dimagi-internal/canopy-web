import type { JSX, ReactNode } from 'react'
import { cn } from 'canopy-ui/lib'

/**
 * The one empty state (canopy-web#2991 §5): a list with nothing in it says so in a sentence, and
 * offers the one thing to do about it when there is one ("New project"). Agents, Projects,
 * Sessions, Activity and the agent's Projects tab all use it, so an empty list looks the same
 * everywhere instead of as five different cards.
 *
 * The sentence is not a heading: an empty list is part of its page, not a section of it.
 */
export function EmptyState({ title, children, action, className }: {
  /** The sentence: "No projects yet." */
  title: ReactNode
  /** At most a line more: why, or what would put something here. */
  children?: ReactNode
  /** The one thing to do about it, usually the page's create button. */
  action?: ReactNode
  className?: string
}): JSX.Element {
  return (
    <div className={cn('rounded-lg border border-dashed border-border px-4 py-8 text-center', className)} data-testid="empty-state">
      <p className="text-[13px] font-medium text-foreground">{title}</p>
      {children && <p className="mx-auto mt-1 max-w-prose text-[12.5px] leading-relaxed text-muted-foreground">{children}</p>}
      {action && <div className="mt-3 flex justify-center">{action}</div>}
    </div>
  )
}

/** An empty value in a table cell or a field: always "—", never "never", "0/0" or "none". */
export const EMPTY_VALUE = '—'

export function EmptyValue({ title }: { title?: string }): JSX.Element {
  return <span className="text-foreground-subtle" title={title}>{EMPTY_VALUE}</span>
}
