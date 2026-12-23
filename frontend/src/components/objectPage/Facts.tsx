import type { JSX, ReactNode } from 'react'

/** An object's page in two columns: what it holds, and a narrow column of facts about it.
 *  On a phone the facts follow. */
export function ObjectColumns({ children, side }: {
  children: ReactNode
  side: ReactNode
}): JSX.Element {
  return (
    <div className="grid gap-x-10 gap-y-8 lg:grid-cols-[minmax(0,1fr)_17rem]">
      <div className="min-w-0">{children}</div>
      <aside aria-label="Details" className="min-w-0 space-y-6">
        {side}
      </aside>
    </div>
  )
}

/** A short list of facts, name beside value; each value may be the control that changes it. */
export function Facts({ title, children, action }: { title?: string; children: ReactNode; action?: ReactNode }): JSX.Element {
  return (
    <section>
      {title && (
        <div className="mb-2 flex items-center justify-between gap-2">
          <h2 className="text-[13px] font-semibold text-foreground">{title}</h2>
          {action}
        </div>
      )}
      <dl className="grid grid-cols-[6rem_minmax(0,1fr)] gap-x-3 gap-y-1 text-[13px]">{children}</dl>
    </section>
  )
}

export function Fact({ label, children }: { label: string; children: ReactNode }): JSX.Element {
  return (
    <>
      <dt className="py-1 text-muted-foreground">{label}</dt>
      <dd className="flex min-h-7 min-w-0 flex-wrap items-center gap-x-2 text-foreground">{children}</dd>
    </>
  )
}
