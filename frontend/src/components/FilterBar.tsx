import { useId, useState, type ComponentProps, type JSX, type ReactNode } from 'react'
import { ListFilter } from 'lucide-react'
import { Button } from 'canopy-ui/ui'
import { readStored, writeStored } from '@/lib/stored'
import { cn } from '@/lib/utils'
import { SearchBox } from './SearchBox'

/**
 * THE row above a list: what everyone uses in view (`lead`, the search), and every other way to narrow or order it
 * behind one button, so the list starts near the top of the page. The button says how many are in use while they are
 * folded, because a list narrowed by something out of sight looks like a list with things missing; "Clear" puts them
 * all back.
 *
 * Use it for a list with a search and any select. A session list has its own (`sessions/SessionFilterBar`), and a
 * list with nothing but a search takes `SearchBox` alone.
 */
export function FilterBar({ lead, search, active = 0, onClear, children, trailing, remember, className }: {
  /** Before the search: the list's few on/off choices, or a line that says what it holds. */
  lead?: ReactNode
  search?: ComponentProps<typeof SearchBox>
  /** How many of `children` are set to something other than their usual. */
  active?: number
  onClear?: () => void
  /** The folded choices, each a `FilterSelect`. Without any there is no button. */
  children?: ReactNode
  /** At the end of the row: a layout switch, the page's create button. */
  trailing?: ReactNode
  /** Keeps it open or folded in this browser, under this name. */
  remember?: string
  className?: string
}): JSX.Element {
  const panel = useId()
  const [open, setOpen] = useState(() => readStored(remember) === '1')
  const toggle = () => {
    writeStored(remember, open ? '' : '1')
    setOpen(!open)
  }
  return (
    <div className={cn('mb-3 space-y-2', className)}>
      <div className="flex flex-wrap items-center gap-2 text-[12px]" role="group" aria-label="Filters">
        {lead}
        {search && <SearchBox {...search} className={cn('min-w-36 flex-1 sm:flex-none', search.className)} />}
        {children && (
          <Button size="sm" variant="outline" aria-expanded={open} aria-controls={panel} data-testid="filters-toggle"
                  onClick={toggle} className={cn('min-h-11 sm:min-h-0', active > 0 && 'border-primary/40 text-primary')}>
            <ListFilter aria-hidden="true" />
            Filter and sort{active > 0 ? ` · ${active}` : ''}
          </Button>
        )}
        {trailing}
      </div>
      {children && (
        <div id={panel} role="group" aria-label="More filters" data-testid="filters-more"
             className={cn('flex-wrap items-end gap-2 rounded-lg border border-border bg-card p-3', open ? 'flex' : 'hidden')}>
          {children}
          {active > 0 && onClear && <Button size="sm" variant="ghost" className="min-h-11 sm:min-h-0" onClick={onClear}>Clear</Button>}
        </div>
      )}
    </div>
  )
}

/** One folded choice: its name over a select. Two to a row on a phone. */
export function FilterSelect({ label, className, children, ...select }: Omit<ComponentProps<'select'>, 'onChange'> & {
  label: string
  onChange: (value: string) => void
}): JSX.Element {
  const { onChange, ...rest } = select
  return (
    <label className={cn('flex min-w-0 flex-[1_1_40%] flex-col gap-1 text-[12px] text-muted-foreground sm:flex-none', className)}>
      {label}
      <select {...rest} onChange={(e) => onChange(e.target.value)} className="w-full sm:max-w-48">{children}</select>
    </label>
  )
}
