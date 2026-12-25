import { useState, type JSX } from 'react'

import { Button } from 'canopy-ui/ui'
import type { PulseProductAreaOut, PulseProductOut } from '@/api/products'
import { PhoneLine, Td, Th, Tr } from '@/components/DataTable'
import { EMPTY_VALUE, EmptyState } from '@/components/EmptyState'
import { EditArea } from './AreaEditing'
import { AreaFlag } from './AreaFlag'
import { SETUP_GUIDE } from './ProductConnection'
import { Sparkline } from './PulseLens'
import { formatValue } from './pulseMath'

// A product's areas for one week, in two tables: its FEATURES, read by who uses them, and the FOUNDATIONS they stand on
// (sign-in, agent access), read by whether they work. The list comes from the product's own manifest and takes effect at
// once; an owner may change an area here (`AreaEditing.tsx`).

type Kind = PulseProductAreaOut['kind']
type Usage = PulseProductAreaOut['usage']

/** The share of an area's use in week `at` that was agents, 0-100; null where the product does not tell them apart. */
export function agentShare(u: Usage, at: number): number | null {
  const people = u?.by_people[at], agents = u?.by_agents[at]
  if (people == null || agents == null || people + agents === 0) return null
  return Math.round((100 * agents) / (people + agents))
}

/** Errors per 100 uses in week `at`; null where either was not counted. */
export function errorRate(u: Usage, at: number): number | null {
  const errors = u?.errors[at], work = u?.work[at]
  return errors == null || !work ? null : Math.round((1000 * errors) / work) / 10
}

/** Whether the product reported week `at` at all. The server sends zeros for a week nobody reported. */
export function wasReported(p: PulseProductOut, at: number): boolean {
  return (p.reports[at]?.state ?? 'none') !== 'none'
}

type Items = NonNullable<Usage>['items'][number]

/** An area's items in one week, the most opened first; a count the product did not report is left out, not shown as 0. */
function AreaItems({ name, items }: { name: string; items: Items }): JSX.Element | null {
  const rows = Object.entries(items).sort(([a, x], [b, y]) => (y.opened ?? -1) - (x.opened ?? -1) || a.localeCompare(b))
  if (rows.length === 0) return null
  return (
    <details className="mt-1 text-[11px] text-muted-foreground">
      <summary className="cursor-pointer">{rows.length} {rows.length === 1 ? 'item' : 'items'}</summary>
      <ul aria-label={`Items of ${name}`} className="mt-1 max-h-64 overflow-y-auto">
        {rows.map(([key, n]) => (
          <li key={key}>
            <span className="text-foreground">{key}</span>{' '}
            {ITEM_COUNTS.filter((c) => n[c] != null).map((c) => `${n[c].toLocaleString()} ${c}`).join(', ')}
          </li>
        ))}
      </ul>
    </details>
  )
}

const ITEM_COUNTS = ['opened', 'stayed', 'blocked'] as const

interface Column { label: string; width: string; value: (u: Usage, at: number) => string }
interface Group {
  kind: Kind; title: string; help: string
  /** What the table says beside the use itself. */
  columns: readonly Column[]
  /** The line drawn week by week. */
  line: { label: string; values: (u: Usage) => readonly (number | null)[] }
}

const count = (v: number | null | undefined): string => (v == null ? EMPTY_VALUE : v.toLocaleString())
const share = (v: number | null | undefined): string => formatValue(v, 'percent')

const GROUPS: readonly Group[] = [
  {
    kind: 'feature', title: 'Features', help: 'What people choose to use.',
    columns: [
      { label: 'By agents', width: 'w-[76px]', value: (u, at) => share(agentShare(u, at)) },
      { label: 'People', width: 'w-[64px]', value: (u, at) => count(u?.people[at]) },
      { label: 'Top share', width: 'w-[76px]', value: (u, at) => share(u?.top_share_pct[at]) },
    ],
    line: { label: 'Use by week', values: (u) => u?.work ?? [] },
  },
  {
    kind: 'foundation', title: 'Foundations',
    help: 'What the features stand on: judged by whether it works, not by how much it is used.',
    columns: [
      { label: 'Errors', width: 'w-[64px]', value: (u, at) => count(u?.errors[at]) },
      { label: 'Failed', width: 'w-[76px]', value: (u, at) => share(errorRate(u, at)) },
    ],
    line: { label: 'Errors by week', values: (u) => u?.errors ?? [] },
  },
]

interface Week {
  at: number
  /** The start of the oldest week a flag is still news from. */
  since: string
}

export function ProductAreas({ p, at, since, onChanged }: Week & { p: PulseProductOut; onChanged: () => void }): JSX.Element {
  const [editing, setEditing] = useState<PulseProductAreaOut | null>(null)
  if (p.areas.length === 0) return <NoAreas />
  return (
    <>
      {GROUPS.map((g) => {
        const areas = p.areas.filter((a) => a.kind === g.kind)
        return areas.length > 0 && (
          <AreaTable key={g.kind} p={p} g={g} areas={areas} at={at} since={since}
                     onEdit={p.may_manage ? setEditing : undefined} />
        )
      })}
      {editing && (
        <EditArea product={p.slug} a={editing} onClose={() => setEditing(null)}
                  onDone={() => { setEditing(null); onChanged() }} />
      )}
    </>
  )
}

function NoAreas(): JSX.Element {
  return (
    <EmptyState title="No areas yet."
                action={<a href={SETUP_GUIDE} target="_blank" rel="noreferrer" className="text-[13px] text-primary hover:underline">Setup guide</a>}>
      Areas are the parts of a product people use. They come from the list the product sends, and each one’s numbers show here.
    </EmptyState>
  )
}

function AreaTable({ p, g, areas, at, since, onEdit }: Week & {
  p: PulseProductOut; g: Group; areas: readonly PulseProductAreaOut[]; onEdit?: (a: PulseProductAreaOut) => void
}): JSX.Element {
  return (
    <div className="overflow-x-auto" data-testid={`pulse-areas-${p.slug}-${g.kind}`}>
      <h3 className="text-[13px] font-medium text-foreground">
        {g.title} <span className="font-normal text-muted-foreground">{g.help}</span>
      </h3>
      <div className="overflow-x-auto">
        <table aria-label={`${g.title} of ${p.name}`}
               className="w-full table-fixed text-[12px] sm:min-w-[760px] [&_td]:pr-3 [&_th]:pr-3">
          <thead className="text-left text-muted-foreground">
            <tr>
              <Th density="none">Area</Th>
              <Th density="none" align="right" className="w-[84px]">Use</Th>
              {g.columns.map((c) => (
                <Th key={c.label} density="none" align="right" hideBelow="sm" className={c.width}>{c.label}</Th>
              ))}
              <Th density="none" hideBelow="sm" className="w-[108px]">{g.line.label}</Th>
              <Th density="none" hideBelow="sm" className="w-[190px]">Flag</Th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {areas.map((a) => (
              <AreaRow key={a.key} p={p} g={g} a={a} at={at} since={since} onEdit={onEdit && (() => onEdit(a))} />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function AreaRow({ p, g, a, at, since, onEdit }: Week & {
  p: PulseProductOut; g: Group; a: PulseProductAreaOut; onEdit?: () => void
}): JSX.Element {
  const shown = wasReported(p, at) ? a.usage : null
  const flag = a.usage?.flags.findLast((f) => f.week >= since)
  const line = g.line.values(a.usage).slice(0, at + 1).map((v, i) => (wasReported(p, i) ? v : null))
  return (
    <Tr top data-testid={`pulse-product-area-${a.key}`}>
      <Td density="cozy" tone="foreground">
        <div className="flex items-baseline gap-2">
          {a.name}
          {onEdit && (
            <Button onClick={onEdit} aria-label={`Edit ${a.name}`}
                    variant="link-muted" size="inline" className="text-[12px]">Edit</Button>
          )}
        </div>
        <div className="text-[11px] text-muted-foreground">{a.description}</div>
        <AreaItems name={a.name} items={shown?.items[at] ?? {}} />
        <PhoneLine>
          {g.columns.map((c) => <span key={c.label}>{c.label} {c.value(shown, at)}</span>)}
          {flag && <AreaFlag flag={flag} />}
        </PhoneLine>
      </Td>
      <Td density="cozy" numeric align="right">
        {count(shown?.work[at])}
        {shown && <div className="text-[11px] text-muted-foreground">{shown.unit}</div>}
      </Td>
      {g.columns.map((c) => (
        <Td key={c.label} density="cozy" hideBelow="sm" numeric align="right">{c.value(shown, at)}</Td>
      ))}
      <Td density="cozy" hideBelow="sm">
        {line.some((v) => v !== null) ? <Sparkline values={line} label={`${a.name}, ${g.line.label.toLowerCase()}`} /> : EMPTY_VALUE}
      </Td>
      <Td density="cozy" hideBelow="sm">{flag && <AreaFlag flag={flag} />}</Td>
    </Tr>
  )
}
