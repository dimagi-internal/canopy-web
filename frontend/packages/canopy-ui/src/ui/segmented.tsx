import { useRef, type KeyboardEvent, type ReactNode } from 'react'

import { cn } from '../lib/cn'

export interface SegmentedOption<T extends string> {
  value: T
  label: ReactNode
  /** Hover text, when the label alone does not say what picking it does. */
  title?: string
  testId?: string
}

const SIZE = {
  xs: 'px-2 py-0.5 text-[11px]',
  sm: 'min-h-10 px-2.5 py-1 text-[12px] sm:min-h-0',
  md: 'min-h-10 px-3 py-1.5 text-[13px] sm:min-h-0',
} as const

/** Pick one of two to four short choices, all in view, applied at once: a radiogroup.
 *  Longer or changing lists are a select; on or off is a `Switch`. `label` names the group
 *  for a screen reader. Picking the current value again does nothing; a `value` that is
 *  none of the options leaves all of them unpicked. The arrow keys move the choice.
 *
 *  The picked option is raised and neutral, not brand-filled: the brand fill means "the
 *  main action here", and a screen has one of those. */
function Segmented<T extends string>({
  value,
  options,
  onChange,
  label,
  size = 'sm',
  disabled = false,
  className,
}: {
  value: T | null
  options: readonly SegmentedOption<T>[]
  onChange: (value: T) => void
  label: string
  size?: keyof typeof SIZE
  disabled?: boolean
  className?: string
}) {
  const buttons = useRef<(HTMLButtonElement | null)[]>([])
  const current = options.findIndex((o) => o.value === value)

  const onKeyDown = (e: KeyboardEvent, i: number) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key]
    if (!step) return
    e.preventDefault()
    const next = (i + step + options.length) % options.length
    buttons.current[next]?.focus()
    onChange(options[next].value)
  }

  return (
    <div
      role="radiogroup"
      aria-label={label}
      data-slot="segmented"
      className={cn('inline-flex w-fit max-w-full overflow-x-auto rounded-md border border-border bg-card p-0.5', className)}
    >
      {options.map((o, i) => {
        const on = i === current
        return (
          <button
            key={o.value}
            ref={(el) => { buttons.current[i] = el }}
            type="button"
            role="radio"
            aria-checked={on}
            tabIndex={i === Math.max(current, 0) ? 0 : -1}
            title={o.title}
            data-testid={o.testId}
            disabled={disabled}
            onKeyDown={(e) => onKeyDown(e, i)}
            onClick={() => {
              if (!on) onChange(o.value)
            }}
            className={cn(
              'shrink-0 whitespace-nowrap rounded font-medium outline-none transition-colors focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
              SIZE[size],
              on ? 'bg-muted text-foreground ring-1 ring-inset ring-input' : 'text-muted-foreground hover:text-foreground',
            )}
          >
            {o.label}
          </button>
        )
      })}
    </div>
  )
}

export { Segmented }
