import { useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import { decideArea, getPulseProducts, type PulseProductAreaOut, type PulseProductOut } from '@/api/products'
import type { PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'
import { AddProduct, ProductConnection } from './ProductConnection'
import { Sparkline } from './PulseLens'
import { headlineIndex, weekLabel } from './pulseMath'

// PRODUCTS: the products this workspace's tree owns, their areas, and each area's weeks (counts only), flagged by the
// busy-areas rule (`apps/pulse/products.py`). An owner sees what is proposed and confirms or rejects it here.

const FLAG = { spike: 'Spike', growth: 'Growing', drop: 'Drop' } as const
const AREA_STATUS: Record<PulseProductAreaOut['status'], string> = { proposed: 'Proposed', confirmed: 'Confirmed' }

export function ProductsView({ slug, weeks }: { slug: string; weeks: number }): JSX.Element {
  const { data, error, reload } = useLoad(() => getPulseProducts(slug, weeks), [slug, weeks])
  const failed = error && <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return failed || <p className="text-[13px] text-muted-foreground">Loading…</p>
  return (
    <div className="space-y-6" data-testid="pulse-products">
      {failed}
      {data.products.length === 0 && (
        <p className="text-[13px] text-muted-foreground" data-testid="pulse-products-empty">
          No product is owned by a workspace here.</p>
      )}
      {data.products.map((p) => <Product key={p.slug} p={p} weeks={data.weeks} onChanged={reload} />)}
      {data.may_add && <AddProduct workspace={slug} onAdded={reload} />}
    </div>
  )
}

/** The share of an area's use in week `at` that was agents, 0-100; null where the product does not tell them apart. */
export function agentShare(u: PulseProductAreaOut['usage'], at: number): number | null {
  const people = u?.by_people[at], agents = u?.by_agents[at]
  if (people == null || agents == null || people + agents === 0) return null
  return Math.round((100 * agents) / (people + agents))
}

/** What the reader should know about week `at` before reading its numbers; '' when it was counted whole. */
export function weekCaveat(p: PulseProductOut, at: number): string {
  const r = p.reports[at]
  if (!r || r.state === 'none') return 'It has not reported that week.'
  return r.state === 'partial' ? 'Part of that week is missing from its count.' : ''
}

const METRIC_WORD: Record<string, string> = {
  requests: 'Requests', actions: 'Actions', people: 'People', sessions: 'Sessions', errors: 'Errors',
  p95_ms: 'Slowest 5%', views: 'Views', top_share_pct: 'Top share',
}

function Meanings({ p }: { p: PulseProductOut }): JSX.Element {
  return (
    <details className="text-[12px] text-muted-foreground">
      <summary className="cursor-pointer">What these numbers count</summary>
      <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1">
        {p.metrics.map((m) => (
          <div key={m.metric} className="contents">
            <dt className="text-foreground">{METRIC_WORD[m.metric] ?? m.metric}</dt>
            <dd>{m.means}{m.adds_up ? '' : ' Not to be added up across areas or weeks.'}</dd>
          </div>
        ))}
        <dt className="text-foreground">By agents</dt>
        <dd>How much of the use was AI agents or other software, including one working for a person, rather than people
          using it themselves.</dd>
      </dl>
    </details>
  )
}

function Product({ p, weeks, onChanged }: {
  p: PulseProductOut; weeks: readonly PulseWeekOut[]; onChanged: () => void
}): JSX.Element {
  const at = headlineIndex(weeks)
  const caveat = weekCaveat(p, at)
  return (
    <section aria-label={p.name} className="space-y-3 rounded-lg border border-border bg-card p-4"
             data-testid={`pulse-product-${p.slug}`}>
      <header>
        <h2 className="flex flex-wrap items-baseline gap-x-3 text-[14px] font-semibold text-foreground">
          {p.name}
          <Link to={scopedPath(p.workspace, `/products/${p.slug}`)}
                className="text-[12px] font-normal text-primary hover:underline">Problems</Link>
        </h2>
        <p className="text-[12px] text-muted-foreground">
          {p.description} Owned by {p.workspace}.
          {p.proposals > 0 ? ` ${p.proposals} proposal${p.proposals === 1 ? '' : 's'} to decide.` : ''}
          {' '}Numbers for the week of {weeks[at] ? weekLabel(weeks[at]) : '—'}; top share is the busiest person’s part of it.
          {caveat && <span className="text-warning"> {caveat}</span>}
        </p>
      </header>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[820px] table-fixed text-[12px] [&_td]:pr-3 [&_th]:pr-3">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Area</Th><Th density="none" className="w-[104px]">Status</Th><Th density="none" align="right" className="w-[72px]">Use</Th>
              <Th density="none" align="right" className="w-[76px]">By agents</Th>
              <Th density="none" align="right" className="w-[64px]">People</Th><Th density="none" align="right" className="w-[76px]">Top share</Th>
              <Th density="none" align="right" className="w-[64px]">Errors</Th><Th density="none" hideBelow="sm" className="w-[108px]">Weeks</Th>
              <Th density="none" className="w-[116px]">Flag</Th></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {p.areas.map((a) => (
              <AreaRow key={a.key} a={a} at={at} since={weeks[Math.max(0, at - 1)]?.start ?? ''} product={p} onChanged={onChanged} />
            ))}
          </tbody>
        </table>
      </div>
      <Meanings p={p} />
      {p.may_manage && <ProductConnection product={p.slug} workspace={p.workspace} />}
    </section>
  )
}

function AreaRow({ a, at, since, product, onChanged }: {
  a: PulseProductAreaOut; at: number
  /** The start of the oldest week a flag is still news from: the last two whole weeks. */
  since: string; product: PulseProductOut; onChanged: () => void
}): JSX.Element {
  const u = a.usage
  const reported = product.reports[at]?.state !== 'none'
  const agents = agentShare(u, at)
  const flag = u?.flags.findLast((f) => f.week >= since)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const decide = async (d: 'confirm' | 'reject') => {
    setBusy(true); setErr('')
    try { await decideArea(product.slug, a.key, d); onChanged() } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const pending = a.pending as { retire?: boolean } | null | undefined
  return (
    <tr data-testid={`pulse-product-area-${a.key}`}>
      <Td density="cozy" tone="foreground">
        <div>{a.name}</div>
        <div className="text-[11px] text-muted-foreground">{a.description}</div>
        {err && <div className="text-[11px] text-destructive">{err}</div>}
      </Td>
      <Td density="none">
        <span className={a.status === 'proposed' ? 'text-warning' : ''}>{AREA_STATUS[a.status]}</span>
        {a.proposal && (
          <div className="mt-1 flex items-center gap-1">
            <span className="text-[11px] text-muted-foreground">
              {a.status === 'proposed' ? 'New' : pending?.retire ? 'Retire?' : 'Change'}
            </span>
            {product.may_manage && (<>
              <Button size="xs" variant="outline" disabled={busy} onClick={() => void decide('confirm')}>Confirm</Button>
              <Button size="xs" variant="ghost" disabled={busy} onClick={() => void decide('reject')}>Reject</Button>
            </>)}
          </div>
        )}
      </Td>
      <Td density="none" numeric align="right" title={u?.unit}>{u && reported ? (u.work[at] ?? '—') : '—'}</Td>
      <Td density="none" numeric align="right">{agents != null ? `${agents}%` : '—'}</Td>
      <Td density="none" numeric align="right">{u?.people[at] ?? '—'}</Td>
      <Td density="none" numeric align="right">{u?.top_share_pct[at] != null ? `${u.top_share_pct[at]}%` : '—'}</Td>
      <Td density="none" numeric align="right">{u?.errors[at] ?? '—'}</Td>
      <Td density="none" hideBelow="sm">{u ? <Sparkline values={u.work.slice(0, at + 1)} label={a.name} /> : null}</Td>
      <Td density="none">
        {flag ? <span className={flag.kind === 'drop' ? 'text-muted-foreground' : 'text-warning'}
                      title={`Against a baseline of ${flag.baseline}`}>
          {FLAG[flag.kind]}, {weekLabel({ start: flag.week, end: flag.week, partial: false })}
        </span> : null}
      </Td>
    </tr>
  )
}
