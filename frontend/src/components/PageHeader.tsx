import { createContext, useContext, type JSX, type ReactNode } from 'react'
import { cn } from 'canopy-ui/lib'

/**
 * The one page header: the page's name as its only H1, one line under it
 * saying what the page is for, and the page's primary action on the right. Home, Agents, an
 * agent's page, Tasks, Projects, Apps, Sessions, Activity and both Settings pages all open with
 * it, so a page's name sits in the same place, at the same size, everywhere.
 *
 * A page has exactly one H1. A frame that already owns the page's H1 (`ObjectPage`: workspace
 * settings, a runner, a vault) wraps its body in `<PageHeaderNested>`, and a `PageHeader` inside
 * it renders as an H2 section header instead — so workspace settings' Members tab reads
 * "Settings" (H1) → "Members" (H2), not three H1s.
 *
 * No page padding: AppLayout's <main> already applies the gutter.
 */
const Nested = createContext(false)

/** Everything inside is a section of a page whose H1 is already drawn. */
export function PageHeaderNested({ children }: { children: ReactNode }): JSX.Element {
  return <Nested.Provider value>{children}</Nested.Provider>
}

export function PageHeader({ title, subtitle, actions, count, status, className }: {
  title: ReactNode
  /** One line saying what the page is for. */
  subtitle?: ReactNode
  /** The page's primary action (a create button), at the right. */
  actions?: ReactNode
  /** How many things the page lists, beside the name. */
  count?: number
  /** A chip beside the name ("3 waiting on you", "View only"). */
  status?: ReactNode
  className?: string
}): JSX.Element {
  const nested = useContext(Nested)
  const Heading = nested ? 'h2' : 'h1'
  return (
    <header className={cn(nested ? 'mb-3' : 'mb-4', 'flex flex-wrap items-start gap-x-4 gap-y-1', className)}>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <Heading className={`${nested ? 'text-base' : 'text-xl'} font-semibold text-foreground`}>{title}</Heading>
          {count !== undefined && <span className="text-[12px] text-muted-foreground">{count}</span>}
          {status}
        </div>
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
      {/* Its own row, so a button never squeezes it into a narrow column on a phone. */}
      {subtitle && <div className="basis-full text-[13px] text-muted-foreground">{subtitle}</div>}
    </header>
  )
}
