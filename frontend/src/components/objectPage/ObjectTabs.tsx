import type { JSX } from 'react'
import { NavLink, resolvePath, useLocation, useNavigate, useResolvedPath } from 'react-router-dom'
import { clsx } from 'clsx'

/** One tab: its own address (relative to the page), its label, and whether it
 *  needs attention (a setup step left, a failing credential) — a dot, so "what is
 *  left" shows from whichever tab you are on. */
export interface ObjectTab {
  to: string
  label: string
  dot?: boolean
  /** A dot's meaning, read aloud. */
  dotLabel?: string
  /** Active only on this exact address (an index tab whose siblings are below it). */
  end?: boolean
}

/**
 * THE tab row of every core object's page (an agent's settings, a workspace's, a
 * runner, a vault). Each tab is a route, so a deep link names a place and a tab
 * loads only its own data. One component, so the style is improved in one place.
 *
 * On a phone a row of more than a few tabs runs off the screen with nothing to say
 * it scrolls, so below sm it is a select instead (the open tab chosen).
 */
export function ObjectTabs({ label, tabs, className, relative = 'route' }: {
  /** What the tabs are, for a screen reader: "Runner", "Workspace settings". */
  label: string
  tabs: ObjectTab[]
  /** Spacing around the row; replaces the default bottom margin. */
  className?: string
  /** How each `to` resolves: against the page's route (a layout rendering its
   *  children, the usual case), or against the current address (a tab row inside
   *  one of those children, e.g. `../security`). */
  relative?: 'route' | 'path'
}): JSX.Element {
  const asSelect = tabs.length > PHONE_STRIP_MAX
  return (
    <>
    {asSelect && <TabSelect label={label} tabs={tabs} relative={relative} className={className} />}
    <nav aria-label={label} className={clsx(
      'gap-1 overflow-x-auto border-b border-border',
      asSelect ? 'hidden sm:flex' : 'flex',
      className ?? 'mb-6',
    )}>
      {tabs.map((t) => (
        <NavLink
          key={t.to}
          to={t.to}
          end={t.end}
          relative={relative}
          className={({ isActive }) =>
            clsx(
              'shrink-0 border-b-2 px-3 py-2 text-[13px] transition-colors',
              isActive
                ? 'border-primary font-medium text-foreground'
                : 'border-transparent text-muted-foreground hover:text-foreground-secondary',
            )
          }
        >
          {t.label}
          {t.dot && (
            <span className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full bg-warning align-middle"
              aria-label={t.dotLabel ?? 'needs attention'} />
          )}
        </NavLink>
      ))}
    </nav>
    </>
  )
}

/** More tabs than this and a phone gets a select: three fit a phone's width. */
const PHONE_STRIP_MAX = 3

function TabSelect({ label, tabs, relative, className }: {
  label: string
  tabs: ObjectTab[]
  relative: 'route' | 'path'
  className?: string
}): JSX.Element {
  const base = useResolvedPath('.', { relative }).pathname
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const paths = tabs.map((t) => resolvePath(t.to, base).pathname)
  // The open tab: the longest address the current one is at or under.
  let open = -1
  paths.forEach((p, i) => {
    const on = pathname === p || (!tabs[i].end && pathname.startsWith(`${p.replace(/\/$/, '')}/`))
    if (on && (open < 0 || p.length > paths[open].length)) open = i
  })
  return (
    <select
      aria-label={label}
      value={open >= 0 ? paths[open] : ''}
      onChange={(e) => navigate(e.target.value)}
      className={clsx(
        'h-9 w-full rounded-md border border-input bg-background px-2 text-[14px] text-foreground sm:hidden',
        className ?? 'mb-6',
      )}
    >
      {open < 0 && <option value="" disabled>Choose a section</option>}
      {tabs.map((t, i) => (
        <option key={t.to} value={paths[i]}>
          {t.label}{t.dot ? ` · ${t.dotLabel ?? 'needs attention'}` : ''}
        </option>
      ))}
    </select>
  )
}
