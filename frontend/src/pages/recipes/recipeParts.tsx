// The pieces a recipe's pages share: a run's request, what happened, its output, the
// headline numbers and the curve of one of them across runs (docs/architecture/recipes.md).
// The members' run page and the public shared-run page draw the same blocks; only the
// members' page passes `sessionHref`, so a shared page never links a session.
import type { JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { StatusBadge } from 'canopy-ui/ui'
import type { StatusTone } from 'canopy-ui/lib'
import { Td, Th, Tr } from '@/components/DataTable'
import type { RunArtifact, RunStep, RunVerdict, SkillUse } from '@/api/recipes'

/** A unit row as both pages draw it; a shared page never has a session. */
export interface UnitRow {
  unit: string
  note: string
  skills?: readonly SkillUse[]
  session_id?: string
}

type Headline = Record<string, unknown>

/** Only an http(s) link is a link; anything else (a `javascript:` URL, a bare name) is text. */
export function safeHref(url: string | null | undefined): string | null {
  if (!url) return null
  return /^https?:\/\//i.test(url.trim()) ? url.trim() : null
}

export function formatValue(v: unknown): string {
  if (typeof v === 'number') {
    if (!Number.isFinite(v)) return String(v)
    return Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2).replace(/0$/, '')
  }
  if (typeof v === 'boolean') return v ? 'yes' : 'no'
  if (typeof v === 'string') return v
  return JSON.stringify(v)
}

function label(key: string): string {
  return key.replace(/_/g, ' ')
}

/** A metric's name, from a recipe's `metrics` (names, or objects naming one). */
export function metricNames(metrics: readonly unknown[] | undefined): string[] {
  return (metrics ?? [])
    .map((m) => (typeof m === 'string' ? m : m && typeof m === 'object' ? String((m as Headline).name ?? (m as Headline).key ?? '') : ''))
    .filter(Boolean)
}

/** The headline's scalar entries, the recipe's metrics first, at most `limit`. */
export function headlineEntries(headline: Headline | undefined, metrics: string[] = [], limit = 3): [string, string][] {
  const h = headline ?? {}
  const scalar = (k: string) => k in h && ['number', 'string', 'boolean'].includes(typeof h[k])
  const keys = [...metrics.filter(scalar), ...Object.keys(h).filter((k) => scalar(k) && !metrics.includes(k))]
  return keys.slice(0, limit).map((k) => [k, formatValue(h[k])])
}

/** The numeric headline keys across runs, the recipe's metrics first, most-reported next. */
export function numericMetrics(headlines: Headline[], metrics: string[] = []): string[] {
  const seen = new Map<string, number>()
  for (const h of headlines) {
    for (const [k, v] of Object.entries(h ?? {})) {
      if (typeof v === 'number' && Number.isFinite(v)) seen.set(k, (seen.get(k) ?? 0) + 1)
    }
  }
  const named = metrics.filter((m) => seen.has(m))
  const rest = [...seen.entries()].filter(([k]) => !named.includes(k)).sort((a, b) => b[1] - a[1]).map(([k]) => k)
  return [...named, ...rest]
}

export function HeadlineNumbers({ headline, metrics, limit = 3 }: { headline: Headline | undefined; metrics?: string[]; limit?: number }): JSX.Element | null {
  const entries = headlineEntries(headline, metrics, limit)
  if (!entries.length) return null
  return (
    <dl className="flex flex-wrap gap-x-4 gap-y-1 text-[12px]">
      {entries.map(([k, v]) => (
        <div key={k} className="flex items-baseline gap-1">
          <dt className="text-muted-foreground">{label(k)}</dt>
          <dd className="font-medium tabular-nums text-foreground">{v}</dd>
        </div>
      ))}
    </dl>
  )
}

/** Fresh: nothing of earlier runs. Builds on: fed earlier runs' outputs and diagnoses. */
export function StartBadge({ start, buildsOn }: { start: string; buildsOn?: readonly string[] }): JSX.Element {
  if (start === 'builds_on') {
    const n = buildsOn?.length ?? 0
    return (
      <StatusBadge tone="special" title={buildsOn?.length ? `Builds on ${buildsOn.join(', ')}` : undefined}>
        {n === 1 ? 'Builds on 1 run' : `Builds on ${n} runs`}
      </StatusBadge>
    )
  }
  return <StatusBadge tone="info">Fresh</StatusBadge>
}

const RUN_TONE: Record<string, StatusTone> = {
  running: 'info',
  in_progress: 'info',
  pending: 'neutral',
  complete: 'success',
  done: 'success',
  failed: 'destructive',
}

export function RunStatus({ status }: { status: string }): JSX.Element {
  const tone = RUN_TONE[status] ?? 'neutral'
  return (
    <StatusBadge tone={tone} dot pulse={tone === 'info'}>
      {label(status)}
    </StatusBadge>
  )
}

export function SkillChips({ skills }: { skills: readonly SkillUse[] }): JSX.Element | null {
  if (!skills.length) return null
  return (
    <ul className="flex flex-wrap gap-1" aria-label="Skills used">
      {skills.map((s) => (
        <li key={s.name} className="inline-flex items-center gap-1 rounded-full border border-border bg-muted px-2 py-0.5 text-[11px] text-foreground">
          <span className="font-mono">{s.name}</span>
          {s.n > 1 && <span className="tabular-nums text-muted-foreground">×{s.n}</span>}
        </li>
      ))}
    </ul>
  )
}

export function Block({ title, children, id }: { title: string; children: ReactNode; id?: string }): JSX.Element {
  return (
    <section aria-labelledby={id} className="mb-8">
      <h2 id={id} className="mb-3 text-[13px] font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h2>
      {children}
    </section>
  )
}

/** The request as a person would have sent it: a chat bubble. */
export function RequestBubble({ text, by }: { text: string; by: string }): JSX.Element {
  return (
    <figure className="m-0 max-w-2xl">
      <blockquote
        className="m-0 whitespace-pre-wrap rounded-2xl rounded-tl-sm border border-border bg-card px-4 py-3 text-[14px] leading-relaxed text-foreground"
        data-testid="request-bubble"
      >
        {text || <span className="text-muted-foreground">No request was recorded for this run.</span>}
      </blockquote>
      {by && <figcaption className="mt-1 pl-1 text-[12px] text-muted-foreground">Sent by {by}</figcaption>}
    </figure>
  )
}

const STEP_TONE: Record<string, StatusTone> = {
  pending: 'neutral',
  running: 'info',
  complete: 'success',
  failed: 'destructive',
  skipped: 'neutral',
}

export function StepsList({ steps = [] }: { steps?: readonly RunStep[] }): JSX.Element {
  if (!steps.length) return <p className="text-[13px] text-muted-foreground">No steps recorded yet.</p>
  return (
    <ol className="space-y-1.5">
      {[...steps]
        .sort((a, b) => (a.ordinal ?? 0) - (b.ordinal ?? 0))
        .map((s) => (
          <li key={s.key} className="flex flex-wrap items-baseline gap-2 text-[13px]">
            <StatusBadge tone={STEP_TONE[s.status ?? 'pending'] ?? 'neutral'}>{s.status ?? 'pending'}</StatusBadge>
            <span className="text-foreground">{s.title || s.key}</span>
            {s.error && <span className="text-[12px] text-destructive">{s.error}</span>}
          </li>
        ))}
    </ol>
  )
}

/** Per-unit rows. `sessionHref` (members' page only) links a unit's session; the
 *  session's own ACL decides whether it opens. */
export function UnitsTable({ units, sessionHref }: { units: readonly UnitRow[]; sessionHref?: (id: string) => string }): JSX.Element | null {
  if (!units.length) return null
  return (
    <table className="mt-4 w-full border-collapse text-sm">
      <thead>
        <Tr rule="bottom" head="xs">
          <Th density="tight">Unit</Th>
          <Th density="tight">Note</Th>
          <Th density="tight">Skills</Th>
          {sessionHref && <Th density="tight">Session</Th>}
        </Tr>
      </thead>
      <tbody>
        {units.map((u, i) => (
          <Tr rule="bottom-last" top key={`${u.unit}-${i}`}>
            <Td density="tight" className="font-medium">{u.unit}</Td>
            <Td density="tight" tone="secondary">{u.note}</Td>
            <Td density="tight"><SkillChips skills={u.skills ?? []} /></Td>
            {sessionHref && (
              <Td density="tight">
                {u.session_id ? (
                  <Link className="text-primary hover:underline" to={sessionHref(u.session_id)}>Open session</Link>
                ) : (
                  <span className="text-muted-foreground">none</span>
                )}
              </Td>
            )}
          </Tr>
        ))}
      </tbody>
    </table>
  )
}

export function ArtifactList({ artifacts = [] }: { artifacts?: readonly RunArtifact[] }): JSX.Element {
  if (!artifacts.length) return <p className="text-[13px] text-muted-foreground">No artifacts recorded.</p>
  return (
    <ul className="space-y-1 text-[13px]">
      {artifacts.map((a) => {
        const href = safeHref(a.url)
        return (
          <li key={`${a.step_key}/${a.name}`} className="flex flex-wrap items-baseline gap-2">
            {href ? (
              <a className="font-medium text-primary hover:underline" href={href} target="_blank" rel="noreferrer">{a.name}</a>
            ) : (
              <span className="font-medium text-foreground">{a.name}</span>
            )}
            {a.role && <span className="text-[12px] text-muted-foreground">{a.role}</span>}
          </li>
        )
      })}
    </ul>
  )
}

/** The verdicts as one compact scorecard. */
export function VerdictScorecard({ verdicts = [] }: { verdicts?: readonly RunVerdict[] }): JSX.Element | null {
  if (!verdicts.length) return null
  return (
    <table className="mt-3 w-full border-collapse text-sm" aria-label="Verdicts">
      <thead>
        <Tr rule="bottom" head="xs">
          <Th density="tight">Step</Th>
          <Th density="tight">Kind</Th>
          <Th density="tight" align="right">Score</Th>
          <Th density="tight">Result</Th>
          <Th density="tight">Why</Th>
        </Tr>
      </thead>
      <tbody>
        {verdicts.map((v) => (
          <Tr rule="bottom-last" top key={`${v.step_key}/${v.kind}`}>
            <Td density="tight">{v.step_key}</Td>
            <Td density="tight" tone="muted">{v.kind}</Td>
            <Td density="tight" numeric align="right">{v.score == null ? '—' : formatValue(v.score)}</Td>
            <Td density="tight">
              {v.passed == null ? (
                <span className="text-muted-foreground">—</span>
              ) : (
                <StatusBadge tone={v.passed ? 'success' : 'destructive'}>{v.passed ? 'passed' : 'failed'}</StatusBadge>
              )}
            </Td>
            <Td density="tight" tone="secondary">{v.rationale}</Td>
          </Tr>
        ))}
      </tbody>
    </table>
  )
}

export function DiagnosisAndNext({ diagnosis, nextChange }: { diagnosis: string; nextChange: string }): JSX.Element | null {
  if (!diagnosis && !nextChange) return null
  return (
    <dl className="mt-4 space-y-3 text-[13px]">
      {diagnosis && (
        <div>
          <dt className="font-medium text-foreground">Diagnosis</dt>
          <dd className="m-0 whitespace-pre-wrap text-foreground-secondary">{diagnosis}</dd>
        </div>
      )}
      {nextChange && (
        <div>
          <dt className="font-medium text-foreground">Next change</dt>
          <dd className="m-0 whitespace-pre-wrap text-foreground-secondary">{nextChange}</dd>
        </div>
      )}
    </dl>
  )
}

export interface CurvePoint {
  label: string
  value: number
}

const W = 560
const H = 120
const PAD = { top: 10, right: 12, bottom: 20, left: 36 }

/** One headline metric across runs, oldest first: inline SVG in `currentColor` with a
 *  title and a description a screen reader reads (the ScopeChart convention). */
export function MetricCurve({ metric, points }: { metric: string; points: readonly CurvePoint[] }): JSX.Element {
  if (points.length < 2) {
    return <p className="text-[13px] text-muted-foreground">The curve starts once two runs report {label(metric)}.</p>
  }
  const values = points.map((p) => p.value)
  const lo = Math.min(0, ...values)
  const hi = Math.max(...values)
  const span = hi - lo || 1
  const iw = W - PAD.left - PAD.right
  const ih = H - PAD.top - PAD.bottom
  const x = (i: number) => PAD.left + (i / (points.length - 1)) * iw
  const y = (v: number) => PAD.top + ih - ((v - lo) / span) * ih
  const line = points.map((p, i) => `${x(i).toFixed(1)},${y(p.value).toFixed(1)}`).join(' ')
  const first = points[0]
  const last = points[points.length - 1]
  const desc = `${label(metric)} across ${points.length} runs: from ${formatValue(first.value)} (${first.label}) to ${formatValue(last.value)} (${last.label}).`
  return (
    <figure className="m-0" data-testid="metric-curve">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-labelledby="metric-curve-title metric-curve-desc" className="h-auto w-full max-w-2xl text-[10px]">
        <title id="metric-curve-title">{`${label(metric)}, run by run`}</title>
        <desc id="metric-curve-desc">{desc}</desc>
        <g className="text-border">
          <line x1={PAD.left} x2={W - PAD.right} y1={y(lo)} y2={y(lo)} stroke="currentColor" />
          <line x1={PAD.left} x2={W - PAD.right} y1={y(hi)} y2={y(hi)} stroke="currentColor" strokeDasharray="2 3" />
        </g>
        <g className="fill-current text-muted-foreground">
          <text x={PAD.left - 6} y={y(hi) + 3} textAnchor="end">{formatValue(hi)}</text>
          <text x={PAD.left - 6} y={y(lo) + 3} textAnchor="end">{formatValue(lo)}</text>
          <text x={x(0)} y={H - 4} textAnchor="start">{first.label}</text>
          <text x={x(points.length - 1)} y={H - 4} textAnchor="end">{last.label}</text>
        </g>
        <polyline points={line} fill="none" stroke="currentColor" strokeWidth={2} className="text-primary" />
        <g className="fill-current text-primary">
          {points.map((p, i) => (
            <circle key={`${p.label}-${i}`} cx={x(i)} cy={y(p.value)} r={2.5}>
              <title>{`${p.label}: ${formatValue(p.value)}`}</title>
            </circle>
          ))}
        </g>
      </svg>
    </figure>
  )
}

export function shortDate(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}
