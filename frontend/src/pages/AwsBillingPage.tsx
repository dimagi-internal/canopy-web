import { useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import { getAwsBilling, uploadAwsBilling, type AwsBillingMonth, type AwsBillingTrend } from '@/api/awsBilling'
import { PageHeader } from '@/components/PageHeader'
import { Td, Th, Tr } from '@/components/DataTable'

/**
 * The labs AWS bill, month by month and split per app (`/aws-billing`, superusers).
 *
 * canopy-web reads nothing from AWS. The numbers are Ada's `bin/ada-aws-spend --json` report,
 * uploaded by Ada (`--upload`) or from this page; every month an upload covers is kept, so the
 * trend grows past any one report's window. An app's number is its direct cost plus its
 * estimated share of the shared infra (RDS, Redis, ALB, VPC, CloudWatch, S3, tax), split by
 * compute share. The split is an estimate. The total is the bill.
 */

const MAX_SERIES = 5

function usd(x: number, cents = false): string {
  return x.toLocaleString(undefined, {
    style: 'currency', currency: 'USD',
    minimumFractionDigits: cents ? 2 : 0, maximumFractionDigits: cents ? 2 : 0,
  })
}

function monthName(m: string, long = false): string {
  const d = new Date(`${m}-01T00:00:00`)
  return Number.isNaN(d.getTime()) ? m
    : d.toLocaleDateString(undefined, { month: long ? 'long' : 'short', year: long ? 'numeric' : '2-digit' })
}

function appCost(m: AwsBillingMonth, app: string): number {
  const a = m.apps[app]
  return a ? (a.direct ?? 0) + (a.shared_est ?? 0) : 0
}

function pct(now: number, before: number): string | null {
  if (!before) return null
  const p = ((now - before) / before) * 100
  if (Math.abs(p) < 0.5) return 'flat'
  return `${p >= 0 ? '+' : ''}${p.toFixed(Math.abs(p) < 10 ? 1 : 0)}%`
}

/** Month to date, run out to the whole month at the same daily rate. */
function projected(m: AwsBillingMonth): number {
  const asOf = new Date(`${m.as_of}T00:00:00`)
  const daysIn = new Date(asOf.getFullYear(), asOf.getMonth() + 1, 0).getDate()
  // The report covers up to (not including) `as_of`.
  const elapsed = Math.max(1, asOf.getDate() - 1)
  return (m.total / elapsed) * daysIn
}

/** The apps in fixed order, each with its slot: color follows the app, never its rank. */
function useSeries(apps: readonly string[]): { app: string; color: string }[] {
  return useMemo(() => {
    const kept = apps.slice(0, MAX_SERIES - (apps.length > MAX_SERIES ? 1 : 0))
    const out = kept.map((app, i) => ({ app, color: `var(--series-${i + 1})` }))
    if (apps.length > kept.length) out.push({ app: 'other', color: `var(--series-${MAX_SERIES})` })
    return out
  }, [apps])
}

function seriesCost(m: AwsBillingMonth, app: string, apps: readonly string[], kept: number): number {
  if (app !== 'other') return appCost(m, app)
  return apps.slice(kept).reduce((s, a) => s + appCost(m, a), 0)
}

// ---------------------------------------------------------------------------------------------

export function AwsBillingPage(): JSX.Element {
  const [data, setData] = useState<AwsBillingTrend | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const file = useRef<HTMLInputElement>(null)

  const load = () => getAwsBilling()
    .then((d) => { setData(d); setError(null) })
    .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load the AWS bill'))
  useEffect(() => { void load() }, [])

  const onFile = async (f: File | undefined) => {
    if (!f) return
    setBusy(true)
    setNotice(null)
    try {
      let report: unknown
      try {
        report = JSON.parse(await f.text())
      } catch {
        throw new Error(`${f.name} is not JSON. Upload the output of \`bin/ada-aws-spend --json\`.`)
      }
      const r = await uploadAwsBilling(report)
      setNotice(`Uploaded: ${r.written.length} month${r.written.length === 1 ? '' : 's'} updated`
        + (r.skipped.length ? `; ${r.skipped.join(', ')} kept from a newer upload` : '') + '.')
      await load()
    } catch (e: unknown) {
      setNotice(e instanceof Error ? e.message : 'Upload failed')
    } finally {
      setBusy(false)
      if (file.current) file.current.value = ''
    }
  }

  const upload = (
    <>
      <input ref={file} type="file" accept="application/json,.json" className="hidden"
        onChange={(e) => void onFile(e.target.files?.[0])} data-testid="aws-billing-file" />
      <Button size="sm" disabled={busy} onClick={() => file.current?.click()}>
        {busy ? 'Uploading…' : 'Upload report'}
      </Button>
    </>
  )

  if (error && !data) return <p className="max-w-2xl text-sm text-destructive">{error}</p>
  if (!data) return <div className="h-64 max-w-5xl animate-pulse rounded-lg bg-muted" />

  return (
    <div className="aws-billing-viz max-w-5xl space-y-8">
      <PageHeader
        title="AWS billing"
        subtitle={data.account
          ? `The labs AWS account (${data.account}), month by month, split per app.`
          : 'The labs AWS account, month by month, split per app.'}
        actions={upload}
      />
      {notice && <p className="text-sm text-muted-foreground" role="status">{notice}</p>}
      {data.months.length === 0 ? <Empty /> : <Trend data={data} selected={selected} onSelect={setSelected} />}
    </div>
  )
}

function Empty(): JSX.Element {
  return (
    <div className="rounded-lg border border-dashed p-6 text-sm text-muted-foreground">
      <p className="font-medium text-foreground">No billing data yet.</p>
      <p className="mt-2">
        Ask Ada for the AWS bill, or run <code className="font-mono">bin/ada-aws-spend --months 12 --upload</code> in
        the ada repo. You can also upload the file <code className="font-mono">bin/ada-aws-spend --months 12 --json</code> writes.
        Cost Explorer goes back about 13 months.
      </p>
    </div>
  )
}

function Trend({ data, selected, onSelect }: {
  data: AwsBillingTrend
  selected: string | null
  onSelect: (m: string) => void
}): JSX.Element {
  const series = useSeries(data.apps)
  const kept = series.filter((s) => s.app !== 'other').length
  const months = data.months
  const full = months.filter((m) => !m.partial)
  const last = full[full.length - 1]
  const prev = full[full.length - 2]
  const mtd = months[months.length - 1]?.partial ? months[months.length - 1] : null
  const current = months.find((m) => m.month === selected) ?? last ?? months[months.length - 1]
  const biggest = last ? [...series].sort((a, b) =>
    seriesCost(last, b.app, data.apps, kept) - seriesCost(last, a.app, data.apps, kept))[0] : null

  return (
    <>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        {last && (
          <Stat label={`${monthName(last.month, true)} (last full month)`} value={usd(last.total)}
            note={prev ? `${pct(last.total, prev.total) ?? '—'} vs ${monthName(prev.month)}` : undefined} />
        )}
        {mtd && (
          <Stat label={`${monthName(mtd.month, true)} so far`} value={usd(mtd.total)}
            note={`On pace for ~${usd(projected(mtd))} (as of ${mtd.as_of})`} />
        )}
        {last && biggest && (
          <Stat label={`Biggest app, ${monthName(last.month)}`} value={biggest.app}
            note={`${usd(seriesCost(last, biggest.app, data.apps, kept))} of ${usd(last.total)}`} />
        )}
      </div>

      <section className="space-y-3">
        <h2 className="text-sm font-medium">Monthly bill by app</h2>
        <Legend series={series} />
        <BarChart months={months} series={series} apps={data.apps} kept={kept}
          selected={current?.month ?? null} onSelect={onSelect} />
        <p className="text-xs text-muted-foreground">
          Each app's number includes its estimated share of shared infrastructure (RDS, Redis, ALB, VPC, CloudWatch,
          S3, tax), split by compute share. The bar's height is the bill; the split between apps is an estimate,
          weighted by today's inventory. Hatched = month to date. Click a month for its detail.
        </p>
      </section>

      <MonthTable months={months} series={series} apps={data.apps} kept={kept}
        selected={current?.month ?? null} onSelect={onSelect} />
      {current && <MonthDetail month={current} apps={data.apps} />}
      {data.latest && <Health latest={data.latest} />}
      <Uploads uploads={data.uploads} />
    </>
  )
}

function Stat({ label, value, note }: { label: string; value: string; note?: string }): JSX.Element {
  return (
    <div className="rounded-lg border p-4">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="mt-1 text-2xl font-semibold tabular-nums">{value}</div>
      {note && <div className="mt-1 text-xs text-muted-foreground">{note}</div>}
    </div>
  )
}

function Legend({ series }: { series: { app: string; color: string }[] }): JSX.Element {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground" aria-label="Apps">
      {series.map((s) => (
        <li key={s.app} className="flex items-center gap-1.5">
          <span className="inline-block size-2.5 rounded-sm" style={{ background: s.color }} aria-hidden />
          {s.app}
        </li>
      ))}
    </ul>
  )
}

// --- the chart: stacked bars, one per month ---------------------------------------------------

const W = 880
const H = 260
const PAD = { top: 12, right: 8, bottom: 24, left: 52 }

function niceMax(v: number): number {
  if (v <= 0) return 1
  const p = 10 ** Math.floor(Math.log10(v))
  const n = v / p
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p
}

/** A bar from (x, y) down `h`, with its top corners rounded by `r`. */
function barPath(x: number, y: number, w: number, h: number, r: number): string {
  const rr = Math.min(r, h, w / 2)
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`
}

function BarChart({ months, series, apps, kept, selected, onSelect }: {
  months: readonly AwsBillingMonth[]
  series: { app: string; color: string }[]
  apps: readonly string[]
  kept: number
  selected: string | null
  onSelect: (m: string) => void
}): JSX.Element {
  const [hover, setHover] = useState<number | null>(null)
  const max = niceMax(Math.max(...months.map((m) => Math.max(m.total, series.reduce(
    (s, x) => s + seriesCost(m, x.app, apps, kept), 0)))))
  const iw = W - PAD.left - PAD.right
  const ih = H - PAD.top - PAD.bottom
  const slot = iw / months.length
  const bw = Math.min(56, slot * 0.64)
  const y = (v: number) => PAD.top + ih - (v / max) * ih
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((t) => t * max)
  const first = months[0]
  const lastM = months[months.length - 1]
  const desc = `Monthly AWS bill from ${monthName(first.month, true)} (${usd(first.total)}) to `
    + `${monthName(lastM.month, true)}${lastM.partial ? ' so far' : ''} (${usd(lastM.total)}), stacked by app.`
  const h = hover !== null ? months[hover] : null

  return (
    <div className="relative" onMouseLeave={() => setHover(null)}>
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-labelledby="aws-bill-title aws-bill-desc"
        className="h-auto w-full text-[11px]" data-testid="aws-billing-chart">
        <title id="aws-bill-title">Monthly AWS bill by app</title>
        <desc id="aws-bill-desc">{desc}</desc>
        <defs>
          <pattern id="aws-mtd" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <line x1="0" y1="0" x2="0" y2="6" stroke="var(--background)" strokeWidth="2.5" opacity="0.55" />
          </pattern>
        </defs>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={PAD.left} x2={W - PAD.right} y1={y(t)} y2={y(t)} stroke="var(--border)"
              strokeDasharray={t === 0 ? undefined : '2 3'} />
            <text x={PAD.left - 6} y={y(t)} dy="0.32em" textAnchor="end" className="fill-muted-foreground">
              {usd(t)}
            </text>
          </g>
        ))}
        {months.map((m, i) => {
          const cx = PAD.left + slot * i + slot / 2
          let acc = 0
          const segs = series.map((s) => {
            const v = seriesCost(m, s.app, apps, kept)
            const y0 = y(acc)
            acc += v
            return { ...s, v, top: y(acc), bottom: y0 }
          }).filter((s) => s.v > 0)
          const isSel = m.month === selected
          return (
            <g key={m.month} onMouseEnter={() => setHover(i)} onClick={() => onSelect(m.month)}
              className="cursor-pointer" data-testid={`aws-bar-${m.month}`}>
              <rect x={cx - slot / 2} y={PAD.top} width={slot} height={ih} fill="transparent" />
              {(hover === i || isSel) && (
                <rect x={cx - slot / 2 + 2} y={PAD.top} width={slot - 4} height={ih} rx={4}
                  fill="currentColor" className="text-muted" opacity={isSel ? 0.9 : 0.5} />
              )}
              {segs.map((s, k) => {
                // A 2px surface gap between segments; only the top segment gets rounded data-end corners.
                const isTop = k === segs.length - 1
                const hgt = Math.max(0, s.bottom - s.top - (isTop ? 0 : 2))
                const d = barPath(cx - bw / 2, s.top + (isTop ? 0 : 2), bw, hgt, isTop ? 4 : 0)
                return (
                  <g key={s.app}>
                    <path d={d} fill={s.color} />
                    {m.partial && <path d={d} fill="url(#aws-mtd)" />}
                  </g>
                )
              })}
              <text x={cx} y={H - PAD.bottom + 14} textAnchor="middle"
                className={isSel ? 'fill-foreground font-medium' : 'fill-muted-foreground'}>
                {monthName(m.month)}{m.partial ? '*' : ''}
              </text>
            </g>
          )
        })}
        {/* Direct labels on the last full month and the partial one: the totals, not every bar. */}
        {months.map((m, i) => {
          const show = i === months.length - 1 || (i === months.length - 2 && months[months.length - 1].partial)
          if (!show) return null
          const cx = PAD.left + slot * i + slot / 2
          return (
            <text key={`l-${m.month}`} x={cx} y={y(m.total) - 5} textAnchor="middle"
              className="fill-foreground font-medium">{usd(m.total)}</text>
          )
        })}
      </svg>
      {h && hover !== null && (
        <div
          className="pointer-events-none absolute top-2 z-10 w-56 rounded-md border bg-popover p-3 text-xs shadow-md"
          style={{
            left: `${((PAD.left + slot * hover + slot / 2) / W) * 100}%`,
            transform: hover > months.length / 2 ? 'translateX(calc(-100% - 12px))' : 'translateX(12px)',
          }}
          role="tooltip"
        >
          <div className="mb-1.5 font-medium text-foreground">
            {monthName(h.month, true)}{h.partial ? ` · to ${h.as_of}` : ''}
          </div>
          <ul className="space-y-1">
            {[...series].reverse().map((s) => {
              const v = seriesCost(h, s.app, apps, kept)
              if (v < 0.5) return null
              return (
                <li key={s.app} className="flex items-center justify-between gap-3">
                  <span className="flex items-center gap-1.5 text-muted-foreground">
                    <span className="inline-block size-2 rounded-sm" style={{ background: s.color }} aria-hidden />
                    {s.app}
                  </span>
                  <span className="tabular-nums text-foreground">{usd(v)}</span>
                </li>
              )
            })}
          </ul>
          <div className="mt-1.5 flex justify-between border-t pt-1.5 font-medium text-foreground">
            <span>Total</span><span className="tabular-nums">{usd(h.total)}</span>
          </div>
          {h.partial && <div className="mt-1 text-muted-foreground">On pace for ~{usd(projected(h))}</div>}
        </div>
      )}
    </div>
  )
}

// --- the table view ---------------------------------------------------------------------------

function MonthTable({ months, series, apps, kept, selected, onSelect }: {
  months: readonly AwsBillingMonth[]
  series: { app: string; color: string }[]
  apps: readonly string[]
  kept: number
  selected: string | null
  onSelect: (m: string) => void
}): JSX.Element {
  const rows = [...months].reverse()
  return (
    <section className="space-y-2">
      <h2 className="text-sm font-medium">By month</h2>
      <div className="overflow-x-auto rounded-lg border">
        <table className="w-full text-sm" data-testid="aws-billing-table">
          <thead>
            <Tr head="label">
              <Th>Month</Th>
              {series.map((s) => <Th key={s.app} className="text-right">{s.app}</Th>)}
              <Th className="text-right">Total</Th>
              <Th className="text-right">vs prior</Th>
            </Tr>
          </thead>
          <tbody>
            {rows.map((m, i) => {
              const before = rows[i + 1]
              return (
                <Tr key={m.month} onClick={() => onSelect(m.month)}
                  className={`cursor-pointer ${m.month === selected ? 'bg-muted/60' : 'hover:bg-muted/40'}`}>
                  <Td>{monthName(m.month, true)}{m.partial ? <span className="text-muted-foreground"> (to {m.as_of})</span> : ''}</Td>
                  {series.map((s) => (
                    <Td key={s.app} className="text-right tabular-nums">{usd(seriesCost(m, s.app, apps, kept))}</Td>
                  ))}
                  <Td className="text-right font-medium tabular-nums">{usd(m.total)}</Td>
                  <Td className="text-right tabular-nums text-muted-foreground">
                    {m.partial || !before ? '—' : pct(m.total, before.total) ?? '—'}
                  </Td>
                </Tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </section>
  )
}

// --- one month's detail ------------------------------------------------------------------------

function MonthDetail({ month, apps }: { month: AwsBillingMonth; apps: readonly string[] }): JSX.Element {
  const pools = new Map<string, Record<string, number>>()
  for (const [app, byPool] of Object.entries(month.by_pool)) {
    for (const [pool, cost] of Object.entries(byPool)) {
      const row = pools.get(pool) ?? {}
      row[app] = (row[app] ?? 0) + cost
      pools.set(pool, row)
    }
  }
  const poolRows = [...pools.entries()]
    .map(([pool, row]) => ({ pool, row, total: Object.values(row).reduce((s, v) => s + v, 0) }))
    .filter((r) => r.total >= 0.5)
    .sort((a, b) => b.total - a.total)
  const cols = apps.filter((a) => poolRows.some((r) => (r.row[a] ?? 0) >= 0.5))

  return (
    <section className="space-y-4">
      <h2 className="text-sm font-medium">
        {monthName(month.month, true)}{month.partial ? ` (to ${month.as_of})` : ''}: where it goes
      </h2>
      <div className="grid items-start gap-6 lg:grid-cols-2">
        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <Tr head="label">
                <Th>Pool</Th>
                {cols.map((a) => <Th key={a} className="pl-3 text-right">{a}</Th>)}
                <Th className="text-right">Total</Th>
              </Tr>
            </thead>
            <tbody>
              {poolRows.map((r) => (
                <Tr key={r.pool}>
                  <Td title={POOL_HELP[r.pool]}>{r.pool}</Td>
                  {cols.map((a) => (
                    <Td key={a} className="text-right tabular-nums">
                      {(r.row[a] ?? 0) >= 0.5 ? usd(r.row[a]) : ''}
                    </Td>
                  ))}
                  <Td className="pl-3 text-right font-medium tabular-nums">{usd(r.total)}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <Tr head="label"><Th>Biggest billed lines</Th><Th className="text-right">$</Th></Tr>
            </thead>
            <tbody>
              {month.top_lines.map((l, i) => (
                <Tr key={i}>
                  <Td>
                    <div>{String(l[0])}</div>
                    <div className="font-mono text-xs text-muted-foreground">{String(l[1])}</div>
                  </Td>
                  <Td className="text-right tabular-nums">{usd(Number(l[2]))}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  )
}

const POOL_HELP: Record<string, string> = {
  fargate: 'Always-on ECS tasks: task count × vCPU/GB',
  ecr_storage: 'Stored container images',
  ecr_egress: 'Images pulled out of AWS (CI build caches)',
  public_ip: '$3.65/mo per public IPv4',
  secrets: '$0.40/mo per secret',
  ec2: 'The canopy cloud runner instances',
  ebs: 'Instance disks, incl. stopped instances',
  shared: 'RDS, Redis, ALB, VPC, CloudWatch, S3, tax — split by compute share',
}

// --- attribution health, from the latest upload ------------------------------------------------

function Health({ latest }: { latest: NonNullable<AwsBillingTrend['latest']> }): JSX.Element {
  const noLifecycle = latest.repos.filter((r) => !r.lifecycle)
  const untagged = [...new Map(latest.untagged.map((u) => [String(u.resource), String(u.guess)])).entries()]
  const items: string[] = [
    ...noLifecycle.map((r) => `ECR ${String(r.repo)} has no lifecycle policy (${String(r.images)} images, ${String(r.untagged)} untagged).`),
    ...latest.stopped.map((s) => `Stopped instance ${String(s.instance)} (${String(s.type)}) still bills its disk.`),
    ...latest.rds.map((d) => `RDS ${String(d.db)} (${String(d.class)}): CPU ${String(d.cpu_avg)}% avg, ${String(d.cpu_max)}% max over 14 days.`),
  ]
  return (
    <section className="space-y-4">
      <h2 className="text-sm font-medium">
        Running now <span className="font-normal text-muted-foreground">(from the upload of {latest.generated})</span>
      </h2>
      {latest.services.length > 0 && (
        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <Tr head="label">
                <Th>Service</Th><Th>App</Th><Th className="text-right">Tasks</Th>
                <Th className="text-right">vCPU</Th><Th className="text-right">GB</Th>
              </Tr>
            </thead>
            <tbody>
              {latest.services.map((s) => (
                <Tr key={String(s.service)}>
                  <Td className="font-mono text-xs">{String(s.service)}</Td>
                  <Td>{String(s.app)}</Td>
                  <Td className="text-right tabular-nums">{String(s.desired)}</Td>
                  <Td className="text-right tabular-nums">{String(s.vcpu)}</Td>
                  <Td className="text-right tabular-nums">{String(s.gb)}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {(items.length > 0 || untagged.length > 0) && (
        <div>
          <h3 className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">Attribution health</h3>
          <ul className="list-disc space-y-1 pl-5 text-sm">
            {items.map((t) => <li key={t}>{t}</li>)}
            {untagged.length > 0 && (
              <li>
                <details>
                  <summary className="cursor-pointer">
                    {untagged.length} resource{untagged.length === 1 ? ' has' : 's have'} no <code>{latest.tag_key}</code> tag
                    and {untagged.length === 1 ? 'is' : 'are'} counted by name. Tag them.
                  </summary>
                  <ul className="mt-1 space-y-0.5 pl-4 text-xs text-muted-foreground">
                    {untagged.map(([r, g]) => <li key={r}><span className="font-mono">{r}</span> → {g}</li>)}
                  </ul>
                </details>
              </li>
            )}
          </ul>
        </div>
      )}
    </section>
  )
}

function Uploads({ uploads }: { uploads: AwsBillingTrend['uploads'] }): JSX.Element | null {
  if (!uploads.length) return null
  return (
    <section className="space-y-1 text-xs text-muted-foreground">
      <h2 className="text-sm font-medium text-foreground">Uploads</h2>
      <ul className="space-y-0.5">
        {uploads.map((u) => (
          <li key={u.id}>
            {new Date(u.uploaded_at).toLocaleString()} by {u.uploaded_by || 'unknown'}: report of {u.generated},
            {' '}{u.months.length} month{u.months.length === 1 ? '' : 's'}
            {u.months.length ? ` (${u.months[0]} – ${u.months[u.months.length - 1]})` : ''}
          </li>
        ))}
      </ul>
    </section>
  )
}
