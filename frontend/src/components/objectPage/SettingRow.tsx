import type { JSX, ReactNode } from 'react'

// THE line of a settings list, on every object's page: what it is and what it does now on
// the left, its control on the right (`Switch` for on/off, `Segmented` for one of two to
// four, a select for more). It saves as it is changed. Anything that needs more than a
// click — logins, administrators, workspaces — gets its own panel below the list.
export function SettingRow({
  label,
  help,
  control,
  children,
  testId,
}: {
  label: string
  /** What the current value means, in a sentence. */
  help?: ReactNode
  control: ReactNode
  /** Extra lines under the row: a warning, an error, a follow-up field. */
  children?: ReactNode
  testId?: string
}): JSX.Element {
  return (
    <div className="flex flex-col gap-1 py-2.5 first:pt-0 last:pb-0" data-testid={testId}>
      <div className="flex items-start gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="text-[13px] font-medium text-foreground">{label}</span>
          {help && <span className="text-[12px] text-muted-foreground">{help}</span>}
        </div>
        <div className="shrink-0">{control}</div>
      </div>
      {children}
    </div>
  )
}
