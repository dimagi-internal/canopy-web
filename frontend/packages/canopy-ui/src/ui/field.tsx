import { cloneElement, useId, type ReactElement, type ReactNode } from 'react'

import { cn } from '../lib/cn'

/** One field of a form: its label above, the control, then a hint or what is wrong with it.
 *  The control is the one child (an `Input`, `Textarea`, `select`); it is given the id and
 *  the description, so a screen reader reads all three together. */
function Field({ label, hint, error, optional = false, className, children }: {
  label: ReactNode
  hint?: ReactNode
  /** What is wrong, in words that say how to fix it. Replaces the hint. */
  error?: ReactNode
  optional?: boolean
  className?: string
  children: ReactElement<{ id?: string; 'aria-describedby'?: string; 'aria-invalid'?: boolean }>
}) {
  const auto = useId()
  const id = children.props.id ?? auto
  const note = error || hint
  return (
    <div data-slot="field" className={cn('flex flex-col gap-1.5', className)}>
      <label htmlFor={id} className="text-[13px] font-medium text-foreground">
        {label}
        {optional && <span className="font-normal text-muted-foreground"> (optional)</span>}
      </label>
      {cloneElement(children, {
        id,
        'aria-describedby': note ? `${id}-note` : undefined,
        'aria-invalid': error ? true : undefined,
      })}
      {note && (
        <p id={`${id}-note`} role={error ? 'alert' : undefined} className={cn('text-[12px]', error ? 'text-destructive' : 'text-muted-foreground')}>
          {note}
        </p>
      )}
    </div>
  )
}

export { Field }
