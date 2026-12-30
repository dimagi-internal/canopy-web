import { useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'

import { Segmented, Loading } from 'canopy-ui/ui'
import { getWorkspaceUsage, type UsageDayTotalOut, type UsageGroupBy, type UsageSummaryOut } from '@/api/workspaces'
import { Td, Th } from '@/components/DataTable'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'
import { DailyBars } from './DailyBars'
import { AdminOnly, HealthViews } from './HealthViews'
import { useTreeRead } from './useTreeRead'

// USAGE: who spent which tokens and what that costs at Anthropic's list price, tree-wide
// (`GET /api/workspaces/{slug}/usage`, apps/events/metering.py). It counts work on a
// subscription as it does work on an API key, so the price is a basis for charging and
// never a bill.

const RANGES = [7, 30, 90] as const
const GROUPS: { value: UsageGroupBy; label: string }[] = [
  { value: 'person', label: 'Person' },
  { value: 'agent', label: 'Agent' },
  { value: 'site', label: 'Site' },
  { value: 'model', label: 'Model' },
  { value: 'conversation', label: 'Conversation' },
]

const dayBefore = (n: number) => new Date(Date.now() - n * 86_400_000).toISOString().slice(0, 10)
const compact = (n: number) => Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 }).format(n)

/** Millionths of a dollar as dollars; a small amount keeps enough digits not to read as nothing. */
export function dollars(micro: number): string {
  const usd = micro / 1_000_000
  if (usd > 0 && usd < 0.01) return '<$0.01'
  return Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD' }).format(usd)
}

export function WorkspaceUsagePage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const [days, setDays] = useState<number>(30)
  const [groupBy, setGroupBy] = useState<UsageGroupBy>('person')
  const [tree, setTree] = useState(true)
  const { data, error, forbidden } = useTreeRead(
    () => getWorkspaceUsage(slug, { since: dayBefore(days - 1), until: dayBefore(0), groupBy, tree }),
    `${slug}:${days}:${groupBy}:${tree}`)

  return (
    <div>
      <HealthViews title="Usage" />
      {!forbidden && <div className="mb-4 flex flex-wrap items-center gap-2 text-[12px]">
        <Segmented label="Range" value={String(days)} onChange={(n) => setDays(Number(n))}
          options={RANGES.map((n) => ({ value: String(n), label: `${n} days` }))} />
        <Segmented label="By" value={groupBy} onChange={(v) => setGroupBy(v as UsageGroupBy)} options={GROUPS} />
        <label className="inline-flex min-h-8 items-center gap-1.5 text-foreground-secondary">
          <input type="checkbox" checked={tree} onChange={(e) => setTree(e.target.checked)} />
          Include workspaces below
        </label>
      </div>}
      {forbidden ? <AdminOnly what="workspace usage" />
        : error ? <p className="text-[13px] text-destructive">{error}</p>
          : !data ? <Loading />
            : <Usage slug={slug} u={data} />}
    </div>
  )
}

function Usage({ slug, u }: { slug: string; u: UsageSummaryOut }): JSX.Element {
  const t = u.totals
  return (
    <div className="space-y-6">
      <section aria-label="Totals" className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
        <Stat label="List price" value={dollars(t.list_price_microusd)} hint="at Anthropic’s API prices" />
        <Stat label="Tokens written" value={compact(t.output_tokens)} />
        <Stat label="Tokens read" value={compact(t.input_tokens + t.cache_creation_tokens)} hint="not from the cache" />
        <Stat label="Read from the cache" value={compact(t.cache_read_tokens)} />
        <Stat label="Turns" value={compact(t.turns)} />
      </section>
      <p className="text-[12px] text-muted-foreground">
        Work on a subscription counts too, so this is what it would cost at list price, not what was billed.
        {t.updated_at && ` Last change ${relativeAge(t.updated_at, new Date(), { seconds: false })}.`}
        {t.unpriced_messages > 0 && ` ${compact(t.unpriced_messages)} calls used a model canopy has no price for; they are not in the price.`}
      </p>

      <section aria-label="Over time" className="grid gap-3 md:grid-cols-2">
        <DailyBars<UsageDayTotalOut> title="List price" days={u.days} format={dollars}
          layers={[{ key: 'list_price_microusd', label: 'List price', className: 'fill-primary' }]} />
        <DailyBars<UsageDayTotalOut> title="Tokens written" days={u.days} format={compact}
          layers={[{ key: 'output_tokens', label: 'Tokens written', className: 'fill-primary' }]} />
      </section>

      <Groups slug={slug} u={u} />
    </div>
  )
}

function Groups({ slug, u }: { slug: string; u: UsageSummaryOut }): JSX.Element {
  const heading = GROUPS.find((g) => g.value === u.group_by)?.label ?? 'Group'
  const people = u.group_by === 'person'
  return (
    <section aria-label={`By ${heading.toLowerCase()}`}>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[720px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="usage-groups">
          <thead className="text-left text-muted-foreground">
            <tr><Th>{heading}</Th>{people && <Th density="none">From</Th>}
              <NumHead>List price</NumHead><NumHead>Tokens written</NumHead><NumHead>Tokens read</NumHead>
              <NumHead>From the cache</NumHead><NumHead>Model calls</NumHead><Th density="none">Last day</Th></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {u.groups.map((g) => (
              <tr key={`${g.kind}:${g.site}:${g.key}`}>
                <Td density="cozy" tone="foreground">{name(slug, u.group_by, g)}</Td>
                {people && <Td density="none" tone="secondary">{g.site || FROM[g.kind] || ''}</Td>}
                <Num>{g.unpriced_messages === g.messages && g.messages > 0 ? 'No price' : dollars(g.list_price_microusd)}</Num>
                <Num>{compact(g.output_tokens)}</Num><Num>{compact(g.input_tokens + g.cache_creation_tokens)}</Num>
                <Num>{compact(g.cache_read_tokens)}</Num><Num>{compact(g.messages)}</Num>
                <Td density="none" tone="secondary">{g.last_day}</Td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {u.groups.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">No tokens were used in this range.</p>}
    </section>
  )
}

const FROM: Record<string, string> = { member: 'Canopy', agent: 'Another agent', none: '' }

function name(slug: string, groupBy: string, g: UsageSummaryOut['groups'][number]): ReactNode {
  if (groupBy === 'conversation') {
    return <Link className="text-primary hover:underline" to={scopedPath(slug, `/sessions/${g.key}`)}>{g.key.slice(0, 8)}</Link>
  }
  if (g.label) return g.label
  if (g.kind === 'visitor') return 'Someone the site had erased'
  return { person: 'Nobody in particular', site: 'Not from a site', agent: 'No agent', model: 'Unknown model' }[groupBy] ?? '—'
}

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }): JSX.Element {
  return (
    <div className="rounded-lg border border-border bg-card px-3 py-2">
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className="text-lg font-semibold tabular-nums text-foreground">{value}</div>
      {hint && <div className="text-[11px] text-muted-foreground">{hint}</div>}
    </div>
  )
}

function Num({ children }: { children: ReactNode }): JSX.Element {
  return <Td density="none" numeric align="right">{children}</Td>
}

function NumHead({ children }: { children: ReactNode }): JSX.Element {
  return <Th density="none" align="right">{children}</Th>
}
