import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { decideArea, getPulseProducts, type PulseProductAreaOut, type PulseProductOut } from '@/api/products'
import type { PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { AddProduct, ProductConnection } from './ProductConnection'
import { Sparkline } from './PulseLens'
import { weekLabel } from './pulseMath'

// PRODUCTS: the products this workspace's tree owns, their areas, and each area's weeks (counts only), flagged by the
// busy-areas rule (`apps/pulse/products.py`). An owner sees what is proposed and confirms or rejects it here.

const FLAG = { spike: 'Spike', growth: 'Growing', drop: 'Drop' } as const
const AREA_STATUS: Record<PulseProductAreaOut['status'], string> = { proposed: 'Proposed', confirmed: 'Confirmed' }

/** The newest whole week's index in `weeks` (else the last). */
export function lastWhole(weeks: readonly PulseWeekOut[]): number {
  for (let i = weeks.length - 1; i >= 0; i--) if (!weeks[i].partial) return i
  return weeks.length - 1
}

export function ProductsView({ slug, weeks }: { slug: string; weeks: number }): JSX.Element {
  const [nonce, setNonce] = useState(0)
  const { data, error } = useLoad(() => getPulseProducts(slug, weeks), [slug, weeks, nonce])
  if (error) return <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return <p className="text-[13px] text-muted-foreground">Loading…</p>
  const reload = () => setNonce((n) => n + 1)
  return (
    <div className="space-y-6" data-testid="pulse-products">
      {data.products.length === 0 && (
        <p className="text-[13px] text-muted-foreground" data-testid="pulse-products-empty">
          No product is owned by a workspace here.</p>
      )}
      {data.products.map((p) => <Product key={p.slug} p={p} weeks={data.weeks} onChanged={reload} />)}
      {data.may_add && <AddProduct workspace={slug} onAdded={reload} />}
    </div>
  )
}

function Product({ p, weeks, onChanged }: {
  p: PulseProductOut; weeks: readonly PulseWeekOut[]; onChanged: () => void
}): JSX.Element {
  const at = lastWhole(weeks)
  return (
    <section aria-label={p.name} className="space-y-3 rounded-lg border border-border bg-card p-4"
             data-testid={`pulse-product-${p.slug}`}>
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">{p.name}</h2>
        <p className="text-[12px] text-muted-foreground">
          {p.description} Owned by {p.workspace}.
          {p.proposals > 0 ? ` ${p.proposals} proposal${p.proposals === 1 ? '' : 's'} to decide.` : ''}
          {' '}Numbers for the week of {weeks[at] ? weekLabel(weeks[at]) : '—'}; top share is the busiest person’s part of it.
        </p>
      </header>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[720px] text-[12px] [&_td]:pr-3 [&_th]:pr-3">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Area</Th><Th density="none">Status</Th><Th density="none" align="right">Use</Th>
              <Th density="none" align="right">People</Th><Th density="none" align="right">Top share</Th>
              <Th density="none" align="right">Errors</Th><Th density="none" hideBelow="sm">Weeks</Th>
              <Th density="none">Flag</Th></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {p.areas.map((a) => (
              <AreaRow key={a.key} a={a} at={at} product={p} onChanged={onChanged} />
            ))}
          </tbody>
        </table>
      </div>
      {p.may_manage && <ProductConnection product={p.slug} workspace={p.workspace} />}
    </section>
  )
}

function AreaRow({ a, at, product, onChanged }: {
  a: PulseProductAreaOut; at: number; product: PulseProductOut; onChanged: () => void
}): JSX.Element {
  const u = a.usage
  const flag = u?.flags[u.flags.length - 1]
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
      <Td density="none" numeric align="right" title={u?.unit}>{u ? (u.work[at] ?? '—') : '—'}</Td>
      <Td density="none" numeric align="right">{u?.people[at] ?? '—'}</Td>
      <Td density="none" numeric align="right">{u?.top_share_pct[at] != null ? `${u.top_share_pct[at]}%` : '—'}</Td>
      <Td density="none" numeric align="right">{u?.errors[at] ?? '—'}</Td>
      <Td density="none" hideBelow="sm">{u ? <Sparkline values={u.work} label={a.name} /> : null}</Td>
      <Td density="none">
        {flag ? <span className={flag.kind === 'drop' ? 'text-muted-foreground' : 'text-warning'}
                      title={`Against a baseline of ${flag.baseline}`}>
          {FLAG[flag.kind]}, {weekLabel({ start: flag.week, end: flag.week, partial: false })}
        </span> : null}
      </Td>
    </tr>
  )
}
