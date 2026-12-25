import { useState, type JSX } from 'react'
import { Loading } from 'canopy-ui/ui'
import { Link } from 'react-router-dom'

import { getPulseProducts, type PulseProductOut } from '@/api/products'
import type { PulseWeekOut } from '@/api/pulse'
import { EmptyState } from '@/components/EmptyState'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'
import { AreaHistory } from './AreaEditing'
import { ProductAreas, wasReported } from './ProductAreas'
import { AddProduct, ProductConnection } from './ProductConnection'
import { headlineIndex, weekLabel } from './pulseMath'

// PRODUCTS: the products this workspace's tree owns, their areas, and each area's weeks (counts only), flagged by the
// busy-areas rule (`apps/pulse/products.py`). The areas themselves are `ProductAreas.tsx`.

export function ProductsView({ slug, weeks }: { slug: string; weeks: number }): JSX.Element {
  // Kept while another range loads, or a key that is shown only once would go with the card it is on.
  const { data, error, reload } = useLoad(() => getPulseProducts(slug, weeks), [slug, weeks], { keepData: true })
  const failed = error && <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return failed || <Loading />
  return (
    <div className="space-y-6" data-testid="pulse-products">
      {failed}
      {data.products.length === 0 && (
        <EmptyState title="No products here yet.">
          A product is anything people use that a workspace here owns. {data.may_add && 'Add the first one below.'}
        </EmptyState>
      )}
      {data.products.map((p) => <Product key={p.slug} p={p} weeks={data.weeks} onChanged={reload} />)}
      {data.may_add && <AddProduct workspace={slug} onAdded={reload} />}
    </div>
  )
}

/** What the reader should know about week `at` before reading its numbers; '' when it was counted whole. */
export function weekCaveat(p: PulseProductOut, at: number): string {
  if (!wasReported(p, at)) return 'It has not reported that week.'
  return p.reports[at].state === 'partial' ? 'Part of that week is missing from its count.' : ''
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
        {p.areas.some((a) => a.usage?.items.some((week) => Object.keys(week).length > 0)) && (
          <>
            <dt className="text-foreground">Items</dt>
            <dd>The things people pick from in an area: the times each was opened, the times someone stayed (was still there
              three minutes later), and the times someone was blocked (tried something not allowed).</dd>
          </>
        )}
        <dt className="text-foreground">Flag</dt>
        <dd>A week far from the ones before it: its number against theirs.</dd>
      </dl>
    </details>
  )
}

function Product({ p, weeks, onChanged }: {
  p: PulseProductOut; weeks: readonly PulseWeekOut[]; onChanged: () => void
}): JSX.Element {
  const at = headlineIndex(weeks)
  const caveat = weekCaveat(p, at)
  const [edits, setEdits] = useState(0)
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
          {' '}Numbers for the week of {weeks[at] ? weekLabel(weeks[at]) : '—'}; top share is the busiest person’s part of it.
          {caveat && <span className="text-warning"> {caveat}</span>}
        </p>
      </header>
      <ProductAreas p={p} at={at} since={weeks[Math.max(0, at - 1)]?.start ?? ''}
                    onChanged={() => { setEdits(edits + 1); onChanged() }} />
      {p.areas.length > 0 && (
        <>
          <Meanings p={p} />
          <AreaHistory product={p.slug} edits={edits} />
        </>
      )}
      {p.may_manage && <ProductConnection product={p.slug} workspace={p.workspace} folded />}
    </section>
  )
}
