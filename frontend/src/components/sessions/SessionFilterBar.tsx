import { type Dispatch, type MouseEvent, type ReactNode, type SetStateAction } from 'react'
import { clsx } from 'clsx'
import { ChevronDown, SlidersHorizontal } from 'lucide-react'
import {
  buttonVariants,
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import {
  DEFAULT_FILTERS,
  MODE_LABEL,
  NO_RUNNER,
  sourceKey,
  type IdeFilters,
  type IdeMode,
  type IdeSession,
} from '@/pages/ide/ideTree'
import { fleetChipLabel, runnerFilterRows, type RunnerChip } from '@/pages/ide/runnerChips'

/**
 * The ONE session filter: a search box and a Filters menu (agents & repos,
 * runners, approval mode, "started by me", and what a surface adds). /ide and
 * the supervisor feed both render it over the same `IdeFilters` model and the
 * same `matches` (ideTree.ts), so a filter means the same thing on both.
 *
 * Responsive: one row that never wraps. On a phone the controls are touch-sized
 * and the search box's text is 16px (smaller makes iOS zoom the page on focus);
 * from `md` up they shrink to the IDE rail's dense size. Each row of a facet
 * has an "only" button — the touch twin of Alt-click — so showing one agent or
 * one runner is one tap on a phone too.
 */

const MODES: readonly IdeMode[] = ['manual', 'auto', 'none']

/** One agent (or agentless repo) in the "Agents & repos" facet. */
export type SourceChip = { key: string; label: string; count: number }

/** One row per agent or agentless repo, busiest first; ties keep list order. */
export function sourceChips<T extends IdeSession>(
  sessions: readonly T[],
  label: (s: T) => string,
): SourceChip[] {
  const by = new Map<string, SourceChip>()
  for (const s of sessions) {
    const k = sourceKey(s)
    const hit = by.get(k)
    if (hit) hit.count += 1
    else by.set(k, { key: k, label: label(s), count: 1 })
  }
  return [...by.values()].sort((a, b) => b.count - a.count)
}

type ListKey = 'hiddenRunners' | 'hiddenSources'

/** Switch these keys of one facet: on if any is off, else all off. */
function toggled(hidden: readonly string[], keys: readonly string[]): string[] {
  const anyOff = keys.some((k) => hidden.includes(k))
  const rest = hidden.filter((k) => !keys.includes(k))
  return anyOff ? rest : [...rest, ...keys]
}

/** Show only these keys of one facet — or everything again if that is already so. */
function soloed(hidden: readonly string[], keys: readonly string[], all: readonly string[]): string[] {
  const others = all.filter((k) => !keys.includes(k))
  const already = keys.every((k) => !hidden.includes(k)) && others.every((k) => hidden.includes(k))
  return already ? [] : others
}

/** How many of a facet's listed rows are switched off (a key no longer listed does not count). */
const offIn = (hidden: readonly string[], listed: readonly string[]) => hidden.filter((k) => listed.includes(k)).length

export function SessionFilterBar({
  filters,
  setFilters,
  runners,
  sources,
  archived = false,
  extra,
  extraActive = false,
  placeholder = 'Filter by title, project or runner',
  testIdPrefix,
  searchRef,
  children,
}: {
  filters: IdeFilters
  setFilters: Dispatch<SetStateAction<IdeFilters>>
  /** The runner facet's rows (`runnerChips`). */
  runners: readonly RunnerChip[]
  /** The agents & repos facet's rows (`sourceChips`); left out when there is only one. */
  sources: readonly SourceChip[]
  /** Offer "Include archived" (a list that can fetch archived sessions). */
  archived?: boolean
  /** Surface-specific checkbox items, at the end of the menu. */
  extra?: ReactNode
  /** Whether `extra` narrows or widens the list now, so the button says so. */
  extraActive?: boolean
  placeholder?: string
  /** `ide` keeps /ide's long-standing test ids (`ide-search`, `ide-filters`, …). */
  testIdPrefix: string
  searchRef?: React.Ref<HTMLInputElement>
  /** Trailing controls on the same row (New session, a More menu). */
  children?: ReactNode
}) {
  const runnerKeys = runners.map((c) => c.key)
  const sourceKeys = sources.map((c) => c.key)
  const flip = (list: ListKey, keys: readonly string[], all: readonly string[], solo: boolean) =>
    setFilters((f) => {
      const hidden = f[list] ?? []
      return { ...f, [list]: solo ? soloed(hidden, keys, all) : toggled(hidden, keys) }
    })
  const runnerOff = offIn(filters.hiddenRunners, runnerKeys)
  const sourceOff = offIn(filters.hiddenSources ?? [], sourceKeys)
  const modesOff = MODES.filter((k) => !filters.modes[k]).length
  const offCount = runnerOff + sourceOff + modesOff
  const active = offCount > 0 || filters.mineOnly || (archived && filters.archived) || extraActive
  const showSources = sources.length > 1
  const reset = () =>
    setFilters((f) => ({ ...DEFAULT_FILTERS, query: f.query, states: f.states, archived: f.archived }))

  return (
    <div className="flex items-center gap-1.5" data-testid={`${testIdPrefix}-filter-bar`}>
      <input
        type="search"
        value={filters.query}
        onChange={(e) => setFilters((f) => ({ ...f, query: e.target.value }))}
        placeholder={placeholder}
        ref={searchRef}
        data-testid={`${testIdPrefix}-search`}
        className="h-11 min-w-0 flex-1 rounded-lg border border-input bg-background px-3 text-base text-foreground placeholder:text-placeholder sm:h-7 sm:rounded-[min(var(--radius-md),12px)] sm:px-2 sm:text-[12px]"
      />
      <DropdownMenu>
        <DropdownMenuTrigger
          data-testid={`${testIdPrefix}-filters`}
          aria-label={`Filters${offCount ? `, ${offCount} off` : ''}${filters.mineOnly ? ', started by me' : ''}${archived && filters.archived ? ', including archived' : ''}`}
          title={offCount ? `${offCount} filter${offCount === 1 ? '' : 's'} off` : 'Filters'}
          // The kit's outline button, so it matches every other control on the row.
          className={clsx(
            buttonVariants({ variant: 'outline', size: 'sm' }),
            'h-11 px-3 sm:h-7 sm:px-2 sm:text-[12px]',
            active ? 'border-primary/40 bg-primary/10 text-foreground' : 'text-muted-foreground',
          )}
        >
          {/* Say how much is filtered out even while the menu is shut — a
              hidden filter that silently narrows the list is worse than clutter. */}
          <SlidersHorizontal className="h-3.5 w-3.5 sm:hidden" aria-hidden />
          <span className="hidden sm:inline">Filters</span>
          {offCount ? <span className="rounded bg-primary/15 px-1 text-[11px] text-primary">{offCount}</span> : null}
          {filters.mineOnly ? <span className="hidden sm:inline">· mine</span> : null}
          {archived && filters.archived ? <span className="hidden sm:inline">· +archived</span> : null}
          <ChevronDown className="h-3 w-3 opacity-60" aria-hidden />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="max-h-[70vh] w-72 max-w-[calc(100vw-1rem)] overflow-y-auto">
          {showSources && (
            <>
              <DropdownMenuLabel className="text-[11px] font-normal text-muted-foreground">Agents &amp; repos</DropdownMenuLabel>
              {sources.map((c) => (
                <FacetItem
                  key={c.key}
                  testId={`${testIdPrefix}-source-${c.key}`}
                  checked={!(filters.hiddenSources ?? []).includes(c.key)}
                  onToggle={(solo) => flip('hiddenSources', [c.key], sourceKeys, solo)}
                  title={c.label}
                  label={c.label}
                  count={c.count}
                />
              ))}
              <DropdownMenuSeparator />
            </>
          )}
          <DropdownMenuLabel className="text-[11px] font-normal text-muted-foreground">
            Runners · Alt-click or “only” to show just one
          </DropdownMenuLabel>
          {runnerFilterRows(runners).map((row) => {
            if (row.kind === 'runner') {
              const c = row.chip
              return (
                <FacetItem
                  key={c.key}
                  testId={`${testIdPrefix}-runner-${c.key}`}
                  checked={!filters.hiddenRunners.includes(c.key)}
                  onToggle={(solo) => flip('hiddenRunners', [c.key], runnerKeys, solo)}
                  title={[c.name, c.host, c.status].filter(Boolean).join(' · ')}
                  dot={c.key === NO_RUNNER ? undefined : c.status === 'online'}
                  label={c.name}
                  count={c.count}
                />
              )
            }
            const keys = row.chips.map((c) => c.key)
            return [
              <FacetItem
                key={`fleet-${row.id}`}
                testId={`${testIdPrefix}-fleet-${row.id}`}
                checked={keys.some((k) => !filters.hiddenRunners.includes(k))}
                onToggle={(solo) => flip('hiddenRunners', keys, runnerKeys, solo)}
                title={`Runner fleet ${row.name}: ${row.chips.length} runner${row.chips.length === 1 ? '' : 's'}`}
                dot={row.status === 'online'}
                label={`${row.name} · fleet`}
                count={row.count}
              />,
              ...row.chips.map((c) => (
                <FacetItem
                  key={c.key}
                  testId={`${testIdPrefix}-runner-${c.key}`}
                  checked={!filters.hiddenRunners.includes(c.key)}
                  onToggle={(solo) => flip('hiddenRunners', [c.key], runnerKeys, solo)}
                  title={[c.name, c.host, c.status].filter(Boolean).join(' · ')}
                  dot={c.status === 'online'}
                  label={fleetChipLabel(c)}
                  count={c.count}
                  indent
                />
              )),
            ]
          })}
          <DropdownMenuSeparator />
          <DropdownMenuLabel className="text-[11px] font-normal text-muted-foreground">Approval mode</DropdownMenuLabel>
          {MODES.map((k) => (
            <DropdownMenuCheckboxItem
              key={k}
              checked={filters.modes[k]}
              onClick={() => setFilters((f) => ({ ...f, modes: { ...f.modes, [k]: !f.modes[k] } }))}
              data-testid={`${testIdPrefix}-mode-${k}`}
              className="min-h-9 text-[13px] md:min-h-0 md:text-[12px]"
            >
              {MODE_LABEL[k]}
            </DropdownMenuCheckboxItem>
          ))}
          <DropdownMenuSeparator />
          <DropdownMenuCheckboxItem
            checked={filters.mineOnly}
            onClick={() => setFilters((f) => ({ ...f, mineOnly: !f.mineOnly }))}
            data-testid={`${testIdPrefix}-mine-only`}
            title="Sessions you started, ran on your own machine or on a schedule you set up, or that an agent dispatched from one of those, and sessions handed to you"
            className="min-h-9 text-[13px] md:min-h-0 md:text-[12px]"
          >
            Started by me
          </DropdownMenuCheckboxItem>
          {archived && (
            <DropdownMenuCheckboxItem
              checked={filters.archived}
              onClick={() => setFilters((f) => ({ ...f, archived: !f.archived }))}
              data-testid={`${testIdPrefix}-archived`}
              className="min-h-9 text-[13px] md:min-h-0 md:text-[12px]"
            >
              Include archived
            </DropdownMenuCheckboxItem>
          )}
          {extra}
          {(offCount > 0 || filters.mineOnly) && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                onClick={reset}
                data-testid={`${testIdPrefix}-filters-reset`}
                className="min-h-9 text-[13px] md:min-h-0 md:text-[12px]"
              >
                Show everything
              </DropdownMenuItem>
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      {children}
    </div>
  )
}

/** One facet row: a checkbox, its count, and an "only" button (Alt-click does the same). */
function FacetItem({ testId, checked, onToggle, title, dot, label, count, indent }: {
  testId: string
  checked: boolean
  onToggle: (solo: boolean) => void
  title: string
  /** Online (green) or not; undefined for rows without a liveness, which get no dot. */
  dot?: boolean
  label: string
  count: number
  indent?: boolean
}) {
  const only = (e: MouseEvent) => {
    // The row's own click would toggle it as well.
    e.preventDefault()
    e.stopPropagation()
    onToggle(true)
  }
  return (
    <DropdownMenuCheckboxItem
      checked={checked}
      onClick={(e) => onToggle(e.altKey)}
      data-testid={testId}
      title={title}
      className={clsx('group min-h-9 text-[13px] md:min-h-0 md:text-[12px]', indent && 'pl-9')}
    >
      {dot !== undefined && (
        <span
          aria-hidden
          className={clsx('mr-1.5 h-1.5 w-1.5 shrink-0 rounded-full', dot ? 'bg-success' : 'bg-muted-foreground/50')}
        />
      )}
      <span className="min-w-0 flex-1 truncate">{label}</span>
      <span className="ml-2 text-[11px] tabular-nums text-muted-foreground">{count}</span>
      <button
        type="button"
        onClick={only}
        data-testid={`${testId}-only`}
        aria-label={`Show only ${label}`}
        className="ml-2 rounded px-1 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground md:invisible md:group-hover:visible md:group-data-[highlighted]:visible"
      >
        only
      </button>
    </DropdownMenuCheckboxItem>
  )
}
