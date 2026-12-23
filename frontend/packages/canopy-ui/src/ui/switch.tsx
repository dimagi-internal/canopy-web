import type { ComponentProps } from 'react'

import { cn } from '../lib/cn'

/** One setting that is on or off, and changes the moment it is pressed. `label` is its
 *  accessible name (the row's visible words). For a field saved with a form, or picking
 *  several of a list, use a checkbox; for one of a few named values, `Segmented`.
 *  `tone="danger"` is for a switch whose ON is the thing to worry about (a hold). */
function Switch({
  checked,
  onCheckedChange,
  label,
  tone = 'primary',
  className,
  ...props
}: Omit<ComponentProps<'button'>, 'aria-label' | 'onChange' | 'onClick' | 'type' | 'role' | 'children'> & {
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  label: string
  tone?: 'primary' | 'danger'
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      data-slot="switch"
      onClick={() => onCheckedChange(!checked)}
      className={cn(
        // The track is 20px tall; the ::before gives a finger 44px without moving the row.
        'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full outline-none transition-colors',
        "before:absolute before:-inset-3 before:content-[''] sm:before:-inset-1",
        'focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50',
        checked ? (tone === 'danger' ? 'bg-destructive' : 'bg-primary') : 'bg-muted-foreground/40',
        className,
      )}
      {...props}
    >
      <span
        aria-hidden="true"
        className={cn(
          'inline-block size-4 rounded-full bg-background shadow transition-transform',
          checked ? 'translate-x-[18px]' : 'translate-x-0.5',
        )}
      />
    </button>
  )
}

export { Switch }
