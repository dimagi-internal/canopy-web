import type { JSX } from 'react'

/** A date edited in place, saved when it is picked: plain text until it is pointed at. */
export function DateField({ label, value, onChange, disabled }: {
  label: string
  value: string | null | undefined
  onChange: (d: string | null) => void
  disabled?: boolean
}): JSX.Element {
  if (disabled) return <span>{value || <span className="text-foreground-subtle">—</span>}</span>
  return (
    <input
      type="date"
      aria-label={label}
      value={value ?? ''}
      onChange={(e) => onChange(e.target.value || null)}
      className="-ml-1 w-[8.5rem] border-transparent bg-transparent px-1 hover:border-input sm:h-7 sm:min-h-0"
    />
  )
}
