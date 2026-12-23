import type { ReactNode } from 'react'

// The two block shapes every core object's page is built from — an agent's, a
// workspace's, a runner's, a vault's — so they cannot drift into looking like
// different products. See ObjectPage for the frame around them.

/** One titled block. The title is a real heading — several of these stand in for
 *  what could be their own rail entries, so each has to read as a destination — and
 *  `scroll-mt` keeps an anchor jump from tucking it under the header. The
 *  description is optional: on Settings each setting already carries its own
 *  one line, and a section blurb above it would be a second layer saying the same
 *  thing. */
export function Section({
  id,
  title,
  description,
  action,
  children,
}: {
  id: string
  title: string
  description?: ReactNode
  /** The section's one button ("Post an update", "New task"), level with its title. */
  action?: ReactNode
  children: ReactNode
}) {
  return (
    <section
      id={id}
      aria-labelledby={`${id}-title`}
      className="mb-10 scroll-mt-6 border-t border-border pt-6 first-of-type:border-t-0 first-of-type:pt-0"
    >
      <div className={`flex flex-wrap items-start justify-between gap-x-4 gap-y-2 ${description ? 'mb-4' : 'mb-3'}`}>
        <div className="min-w-0">
          <h2 id={`${id}-title`} className="text-[15px] font-semibold text-foreground">
            {title}
          </h2>
          {description && <p className="mt-0.5 text-[12px] text-muted-foreground">{description}</p>}
        </div>
        {action && <div className="flex shrink-0 items-center gap-2">{action}</div>}
      </div>
      {children}
    </section>
  )
}

/** One setting: one line saying what it is, and the control. "Who can change
 *  this" is shown only to someone who CAN'T — they would otherwise discover it
 *  by clicking and reading an error — and is noise to everyone who can.
 *  `canEdit` is a display hint only; the server still decides. */
export function Setting({
  title,
  who,
  canEdit,
  description,
  children,
}: {
  title: string
  /** Who may change it, as a noun phrase: "Echo's admins". */
  who: string
  canEdit: boolean
  description: string
  children: ReactNode
}) {
  return (
    <div className="p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h3 className="text-[13px] font-semibold text-foreground">{title}</h3>
        {!canEdit && <span className="text-[11px] text-muted-foreground">Only {who} can change this.</span>}
      </div>
      <p className="mt-1 mb-3 text-[12px] text-muted-foreground">{description}</p>
      {children}
    </div>
  )
}
