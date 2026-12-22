import { type JSX, type ReactNode } from 'react'

import { scopedPath } from '@/lib/scopedLinks'

// What every section of the Brain page's "Setup and audit" tab is built from.

/** Where one session's page is. */
export const sessionHref = (workspace: string, id: string) => scopedPath(workspace, `/sessions/${id}`)

/** What to say about a failure: its own words, or `otherwise` when it has none. */
export const messageOf = (e: unknown, otherwise: string): string => (e instanceof Error ? e.message : otherwise)

/** A small control in a section's form. */
export const FIELD = 'rounded-md border border-input bg-background px-1.5 py-0.5 text-xs text-foreground'

export function Section({ title, note, children }: { title: string; note?: ReactNode; children: ReactNode }): JSX.Element {
  return (
    <section className="space-y-2 rounded-xl border border-border bg-card p-4" aria-label={title}>
      <h2 className="text-sm font-semibold text-foreground">{title}</h2>
      {note && <p className="text-xs text-muted-foreground">{note}</p>}
      {children}
    </section>
  )
}

/** A table that scrolls sideways on a phone instead of breaking the page. */
export function Table({ children }: { children: ReactNode }): JSX.Element {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[13px] [&_td]:pr-3 [&_th]:pr-3 [&_td:last-child]:pr-0 [&_th:last-child]:pr-0">{children}</table>
    </div>
  )
}

export const Empty = ({ children }: { children: ReactNode }) => <p className="text-xs text-muted-foreground">{children}</p>
