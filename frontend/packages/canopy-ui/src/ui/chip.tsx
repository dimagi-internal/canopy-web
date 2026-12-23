import type { ComponentProps } from 'react'

import { cn } from '../lib/cn'

/** A pill that is on or off: a filter over a list, or one of several you may pick
 *  together. For one of a few, `Segmented`; for a setting, `Switch`. */
function Chip({
  pressed,
  onPressedChange,
  count,
  className,
  children,
  ...props
}: Omit<ComponentProps<'button'>, 'aria-pressed' | 'onClick' | 'type'> & {
  pressed: boolean
  onPressedChange: (pressed: boolean) => void
  /** How many things it stands for, after the words. */
  count?: number
}) {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      data-slot="chip"
      onClick={() => onPressedChange(!pressed)}
      className={cn(
        'inline-flex min-h-10 shrink-0 items-center gap-1 whitespace-nowrap rounded-full border px-2.5 text-[12px] outline-none transition-colors sm:min-h-6',
        'focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
        pressed
          ? 'border-primary/30 bg-primary/10 font-medium text-primary'
          : 'border-border text-muted-foreground hover:border-input hover:text-foreground',
        className,
      )}
      {...props}
    >
      {children}
      {count !== undefined && <span className="tabular-nums">{count}</span>}
    </button>
  )
}

export { Chip }
