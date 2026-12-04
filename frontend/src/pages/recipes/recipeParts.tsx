// The pieces a recipe's pages share: a run's request, what happened, its output, the
// recipe's metrics (labelled, formatted and in the recipe's order everywhere) and the curve
// of one of them across runs (docs/architecture/recipes.md). The members' run page and the
// public shared-run page draw the same blocks; only the members' page passes `sessionHref`,
// so a shared page never links a session.
import type { JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { StatusBadge } from 'canopy-ui/ui'
import type { StatusTone } from 'canopy-ui/lib'
import { Td, Th, Tr } from '@/components/DataTable'
import type { RunArtifact, RunStep, RunVerdict, SkillUse } from '@/api/recipes'

/** A unit row as both pages draw it; a shared page never has a session or a prompt. */
export interface UnitRow {
  unit: string
  note: string
  skills?: readonly SkillUse[]
  session_id?: string
  prompt?: string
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

export function humanize(key: string): string {
  const words = key.replace(/_/g, ' ').trim()
  return words.charAt(0).toUpperCase() + words.slice(1)
}

// ---- metrics ------------------------------------------------------------------

export type MetricFormat = 'percent' | 'count' | 'number'

/** One of a recipe's metrics as a page shows it. */
export interface MetricSpec {
  key: string
  label: string
  format?: MetricFormat
  hint?: string
  higherIsBetter?: boolean
}

const FORMATS: readonly string[] = ['percent', 'count', 'number']

/** A recipe's `metrics` (names, or objects naming one by `key`), in the recipe's order. */
export function metricSpecs(metrics: readonly unknown[] | undefined): MetricSpec[] {
  const out: MetricSpec[] = []
  for (const m of metrics ?? []) {
    if (typeof m === 'string' && m.trim()) {
      out.push({ key: m, label: humanize(m) })
    } else if (m && typeof m === 'object') {
      const o = m as Headline
      const key = String(o.key ?? o.name ?? '').trim()
      if (!key) continue
      out.push({
        key,
        label: typeof o.label === 'string' && o.label.trim() ? o.label : humanize(key),
        format: typeof o.format === 'string' && FORMATS.includes(o.format) ? (o.format as MetricFormat) : undefined,
        hint: typeof o.hint === 'string' && o.hint.trim() ? o.hint : undefined,
        higherIsBetter: typeof o.higher_is_better === 'boolean' ? o.higher_is_better : undefined,
      })
    }
  }
  return out
}

/** A headline value: a scalar, or `{value, scope}`. Null when the run lacks it. */
export function headlineValue(v: unknown): { value: number | string | boolean; scope?: string } | null {
  if (typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean') return { value: v }
  if (v && typeof v === 'object' && !Array.isArray(v) && 'value' in v) {
    const o = v as Headline
    const inner = o.value
    if (typeof inner !== 'number' && typeof inner !== 'string' && typeof inner !== 'boolean') return null
    return { value: inner, scope: typeof o.scope === 'string' && o.scope ? o.scope : undefined }
  }
  return null
}

/** The number a headline value carries, for a curve. */
export function headlineNumber(v: unknown): number | null {
  const h = headlineValue(v)
  return h && typeof h.value === 'number' && Number.isFinite(h.value) ? h.value : null
}

/** A metric's value as text: `percent` reads a 0–1 share as "31%". */
export function formatMetric(v: unknown, format?: MetricFormat): string {
  if (v == null) return '—'
  if (typeof v === 'number' && Number.isFinite(v)) {
    if (format === 'percent') return `${Math.round(Math.abs(v) <= 1 ? v * 100 : v)}%`
    if (format === 'count') return Math.round(v).toLocaleString()
  }
  return formatValue(v)
}

/** The metrics to show: the recipe's, in its order; a recipe that names none shows what
 *  its runs report, in the order first seen. */
export function specsFor(recipeMetrics: readonly unknown[] | undefined, headlines: readonly (Headline | undefined)[]): MetricSpec[] {
  const named = metricSpecs(recipeMetrics)
  if (named.length) return named
  return extraKeys(headlines, []).map((key) => ({ key, label: humanize(key) }))
}

function extraKeys(headlines: readonly (Headline | undefined)[], known: readonly string[]): string[] {
  const seen: string[] = []
  for (const h of headlines) {
    for (const [k, v] of Object.entries(h ?? {})) {
      if (!known.includes(k) && !seen.includes(k) && headlineValue(v)) seen.push(k)
    }
  }
  return seen
}

/** The recipe's metrics for one run, each labelled, formatted, "—" where the run lacks
 *  it, with its hint as a tooltip and a value's scope as small text. `extras` also shows
 *  what the run reports beyond the recipe's metrics. `layout="rows"` lines them up so
 *  cards side by side compare row for row. */
export function MetricValues({
  headline,
  specs,
  limit,
  extras = false,
  layout = 'inline',
}: {
  headline: Headline | undefined
  specs: readonly MetricSpec[]
  limit?: number
  extras?: boolean
  layout?: 'inline' | 'rows'
}): JSX.Element | null {
  const h = headline ?? {}
  const shown: MetricSpec[] = [...specs]
  if (extras) {
    for (const key of extraKeys([h], specs.map((s) => s.key))) shown.push({ key, label: humanize(key) })
  }
  const entries = limit ? shown.slice(0, limit) : shown
  if (!entries.length) return null
  const rows = layout === 'rows'
  return (
    <dl
      className={rows ? 'grid grid-cols-[1fr_auto] gap-x-3 gap-y-0.5 text-[12px]' : 'flex flex-wrap gap-x-4 gap-y-1 text-[12px]'}
      aria-label="Metrics"
    >
      {entries.map((s) => {
        const v = headlineValue(h[s.key])
        return (
          <div key={s.key} className={rows ? 'contents' : 'flex items-baseline gap-1'} data-metric={s.key}>
            <dt
              className={`text-muted-foreground ${s.hint ? 'cursor-help underline decoration-dotted underline-offset-2' : ''}`}
              title={s.hint}
            >
              {s.label}
            </dt>
            <dd className={`m-0 font-medium tabular-nums text-foreground ${rows ? 'text-right' : ''}`}>
              {v ? formatMetric(v.value, s.format) : <span className="text-muted-foreground">—</span>}
              {v?.scope && <span className="ml-1 text-[11px] font-normal text-muted-foreground">{v.scope}</span>}
            </dd>
          </div>
        )
      })}
    </dl>
  )
}

// ---- runs ----------------------------------------------------------------------

/** A run's name: its own title, else "Run N · vX", N counting the recipe's runs oldest first. */
export function runTitle(
  run: { ext_id: string; title?: string | null; version: number },
  runs: readonly { ext_id: string; created_at: string }[] = [],
): string {
  if (run.title?.trim()) return run.title.trim()
  const oldestFirst = [...runs].sort((a, b) => a.created_at.localeCompare(b.created_at))
  const n = oldestFirst.findIndex((r) => r.ext_id === run.ext_id)
  return n >= 0 ? `Run ${n + 1} · v${run.version}` : `Run · v${run.version}`
}

/** Started fresh: given nothing of earlier runs. Builds on: given their outputs and diagnoses. */
export function StartBadge({ start, buildsOn }: { start: string; buildsOn?: readonly string[] }): JSX.Element {
  if (start === 'builds_on') {
    const n = buildsOn?.length ?? 0
    const list = buildsOn?.length ? `: ${buildsOn.join(', ')}` : ''
    return (
      <StatusBadge tone="special" title={`This run was given the outputs and diagnoses of earlier runs${list}`}>
        {n === 1 ? 'Builds on 1 run' : `Builds on ${n} runs`}
      </StatusBadge>
    )
  }
  return (
    <StatusBadge tone="info" title="no earlier runs were given to this run">
      Started fresh
    </StatusBadge>
  )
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
      {status.replace(/_/g, ' ')}
    </StatusBadge>
  )
}

export function SkillChips({ skills }: { skills: readonly SkillUse[] }): JSX.Element | null {
  if (!skills.length) return null
  return (
    <ul className="flex flex-wrap gap-1" aria-label="Tools and skills used">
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

/** The first sentence of `text` and the rest ("" when there is none). */
export function splitFirstSentence(text: string): [string, string] {
  const t = (text ?? '').trim()
  const m = /[.!?](?=\s+["“(]?[A-Z0-9])|\n/.exec(t)
  if (!m) return [t, '']
  const cut = m[0] === '\n' ? m.index : m.index + 1
  return [t.slice(0, cut).trim(), t.slice(cut).trim()]
}

/** Long prose as its first sentence, with the rest behind "more". */
export function FirstSentence({ text, className = '' }: { text: string; className?: string }): JSX.Element | null {
  const [first, rest] = splitFirstSentence(text)
  if (!first) return null
  return (
    <div className={className}>
      <p className="m-0">{first}</p>
      {rest && (
        <details className="mt-0.5">
          <summary className="cursor-pointer text-[12px] text-primary">more</summary>
          <p className="m-0 mt-1 whitespace-pre-wrap">{rest}</p>
        </details>
      )}
    </div>
  )
}

/** The person's message, verbatim, as a chat bubble, with who sent it and where. A run with
 *  no recorded message says so: nothing is made up in its place. */
export function RequestBubble({ text, by, source }: { text: string; by: string; source?: string }): JSX.Element {
  if (!text.trim()) {
    return (
      <p className="m-0 rounded-2xl border border-dashed border-border px-4 py-3 text-[13px] text-muted-foreground" data-testid="request-bubble">
        No person’s message recorded for this run.
      </p>
    )
  }
  return (
    <figure className="m-0 max-w-2xl">
      <blockquote
        className="m-0 whitespace-pre-wrap rounded-2xl rounded-tl-sm border border-border bg-card px-4 py-3 text-[14px] leading-relaxed text-foreground"
        data-testid="request-bubble"
      >
        {text}
      </blockquote>
      {(by || source) && (
        <figcaption className="mt-1 pl-1 text-[12px] text-muted-foreground">
          {by && <div>Sent by {by}</div>}
          {source && <div data-testid="request-source">{source}</div>}
        </figcaption>
      )}
    </figure>
  )
}

/** A prompt the agent received, verbatim, behind a disclosure. */
export function ExactPrompt({ text, testId, summary = 'Exact prompt' }: { text: string; testId?: string; summary?: string }): JSX.Element {
  return (
    <details className="mt-1 text-[12px]" data-testid={testId}>
      <summary className="cursor-pointer text-primary">{summary}</summary>
      <p className="m-0 mt-1 text-muted-foreground">The exact text the agent received.</p>
      <pre className="mt-1 max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]">{text}</pre>
    </details>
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

// ---- artifacts -----------------------------------------------------------------

function escapeRe(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** The run's files sorted for reading: its combined output(s) (role `output`), each unit's
 *  files (matched by the unit's name as a word in the file's name, longest name winning),
 *  and the rest. */
export function sortArtifacts(
  artifacts: readonly RunArtifact[],
  unitNames: readonly string[],
): { results: RunArtifact[]; byUnit: Map<string, RunArtifact[]>; rest: RunArtifact[] } {
  const results: RunArtifact[] = []
  const byUnit = new Map<string, RunArtifact[]>()
  const rest: RunArtifact[] = []
  const names = [...new Set(unitNames.filter((n) => n.trim()))].sort((a, b) => b.length - a.length)
  const patterns = names.map((n) => [n, new RegExp(`(^|[^\\p{L}\\p{N}])${escapeRe(n)}($|[^\\p{L}\\p{N}])`, 'iu')] as const)
  for (const a of artifacts) {
    if (a.role === 'output') {
      results.push(a)
      continue
    }
    const hit = patterns.find(([, re]) => re.test(a.name))
    if (hit) byUnit.set(hit[0], [...(byUnit.get(hit[0]) ?? []), a])
    else rest.push(a)
  }
  return { results, byUnit, rest }
}

function ArtifactLink({ a }: { a: RunArtifact }): JSX.Element {
  const href = safeHref(a.url)
  return href ? (
    <a className="font-medium text-primary hover:underline" href={href} target="_blank" rel="noreferrer">{a.name}</a>
  ) : (
    <span className="font-medium text-foreground">{a.name}</span>
  )
}

export function ArtifactList({ artifacts = [] }: { artifacts?: readonly RunArtifact[] }): JSX.Element {
  if (!artifacts.length) return <p className="text-[13px] text-muted-foreground">No files recorded.</p>
  return (
    <ul className="space-y-1 text-[13px]">
      {artifacts.map((a) => (
        <li key={`${a.step_key}/${a.name}`}>
          <ArtifactLink a={a} />
        </li>
      ))}
    </ul>
  )
}

/** The run's combined output(s) first, as "Results"; files no unit row shows, folded below. */
export function RunFiles({ results, rest }: { results: readonly RunArtifact[]; rest: readonly RunArtifact[] }): JSX.Element {
  if (!results.length && !rest.length) return <p className="text-[13px] text-muted-foreground">No files recorded.</p>
  if (!results.length) return <ArtifactList artifacts={rest} />
  const unitish = rest.some((a) => /unit/i.test(a.role ?? ''))
  return (
    <div data-testid="run-results">
      <h3 className="mb-1 text-[14px] font-semibold text-foreground">Results</h3>
      <ArtifactList artifacts={results} />
      {rest.length > 0 && (
        <details className="mt-2 text-[13px]">
          <summary className="cursor-pointer text-[12px] text-primary">
            {unitish ? 'Per-unit files' : 'Other files'} ({rest.length})
          </summary>
          <div className="mt-1">
            <ArtifactList artifacts={rest} />
          </div>
        </details>
      )}
    </div>
  )
}

/** Per-unit rows: each unit's note, tools and skills, its own files and, when recorded, the
 *  exact prompt its agent received. `sessionHref` (members' page only) links a unit's
 *  session; the session's own ACL decides whether it opens. */
export function UnitsTable({
  units,
  sessionHref,
  files,
}: {
  units: readonly UnitRow[]
  sessionHref?: (id: string) => string
  files?: Map<string, RunArtifact[]>
}): JSX.Element | null {
  if (!units.length) return null
  const hasFiles = !!files && units.some((u) => files.get(u.unit)?.length)
  return (
    <div className="mt-4 overflow-x-auto">
      <table className="w-full border-collapse text-sm">
        <thead>
          <Tr rule="bottom" head="xs">
            <Th density="tight">Unit</Th>
            <Th density="tight">Note</Th>
            <Th density="tight">Tools and skills</Th>
            {hasFiles && <Th density="tight">Files</Th>}
            {sessionHref && <Th density="tight">Session</Th>}
          </Tr>
        </thead>
        <tbody>
          {units.map((u, i) => (
            <Tr rule="bottom-last" top key={`${u.unit}-${i}`}>
              <Td density="tight" className="align-top font-medium">
                {u.unit}
                {u.prompt && <ExactPrompt text={u.prompt} testId={`unit-prompt-${u.unit}`} />}
              </Td>
              <Td density="tight" tone="secondary">{u.note}</Td>
              <Td density="tight"><SkillChips skills={u.skills ?? []} /></Td>
              {hasFiles && (
                <Td density="tight">
                  {(files?.get(u.unit) ?? []).map((a) => (
                    <div key={`${a.step_key}/${a.name}`}><ArtifactLink a={a} /></div>
                  ))}
                </Td>
              )}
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
    </div>
  )
}

// ---- verdicts ------------------------------------------------------------------

/** The scores as one table: which metric (the recipe's label for `criteria.metric`, else
 *  the step), its score formatted as the metric says, and why. */
export function VerdictScorecard({ verdicts = [], specs = [] }: { verdicts?: readonly RunVerdict[]; specs?: readonly MetricSpec[] }): JSX.Element | null {
  if (!verdicts.length) return null
  const byKey = new Map(specs.map((s) => [s.key, s]))
  return (
    <div className="mt-3 overflow-x-auto">
      <table className="w-full border-collapse text-sm" aria-label="Scores">
        <thead>
          <Tr rule="bottom" head="xs">
            <Th density="tight">Metric</Th>
            <Th density="tight" align="right">Score</Th>
            <Th density="tight">Why</Th>
          </Tr>
        </thead>
        <tbody>
          {verdicts.map((v, i) => {
            const key = typeof v.criteria?.metric === 'string' ? v.criteria.metric : ''
            const spec = key ? byKey.get(key) : undefined
            const name = spec?.label ?? (key ? humanize(key) : humanize(v.step_key))
            return (
              <Tr rule="bottom-last" top key={`${v.step_key}/${key}/${i}`}>
                <Td density="tight" className="font-medium">
                  <span title={spec?.hint}>{name}</span>
                </Td>
                <Td density="tight" numeric align="right">
                  {v.score == null ? '—' : formatMetric(v.score, spec?.format)}
                  {v.passed != null && (
                    <span className="ml-1">
                      <StatusBadge tone={v.passed ? 'success' : 'destructive'}>{v.passed ? 'passed' : 'failed'}</StatusBadge>
                    </span>
                  )}
                </Td>
                <Td density="tight" tone="secondary">{v.rationale}</Td>
              </Tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export function DiagnosisAndNext({ diagnosis, nextChange }: { diagnosis: string; nextChange: string }): JSX.Element | null {
  if (!diagnosis && !nextChange) return null
  return (
    <dl className="mt-4 space-y-3 text-[13px]">
      {diagnosis && (
        <div>
          <dt className="font-medium text-foreground">What it found</dt>
          <dd className="m-0 whitespace-pre-wrap text-foreground-secondary">{diagnosis}</dd>
        </div>
      )}
      {nextChange && (
        <div>
          <dt className="font-medium text-foreground">What to change next</dt>
          <dd className="m-0 whitespace-pre-wrap text-foreground-secondary">{nextChange}</dd>
        </div>
      )}
    </dl>
  )
}

// ---- the curve -----------------------------------------------------------------

export interface CurvePoint {
  label: string
  value: number
}

const W = 560
const H = 120
const PAD = { top: 10, right: 12, bottom: 20, left: 36 }

/** One metric across runs, oldest first: inline SVG in `currentColor` with a title and a
 *  description a screen reader reads (the ScopeChart convention). */
export function MetricCurve({ spec, points }: { spec: MetricSpec; points: readonly CurvePoint[] }): JSX.Element {
  if (points.length < 2) {
    const n = points.length
    return (
      <p className="text-[13px] text-muted-foreground" data-testid="metric-curve-empty">
        {n === 0 ? 'No run reports' : 'Only one run reports'} {spec.label.toLowerCase()} so far; the curve needs two.
      </p>
    )
  }
  const fmt = (v: number) => formatMetric(v, spec.format)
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
  const desc = `${spec.label} across ${points.length} runs: from ${fmt(first.value)} (${first.label}) to ${fmt(last.value)} (${last.label}).`
  return (
    <figure className="m-0" data-testid="metric-curve">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-labelledby="metric-curve-title metric-curve-desc" className="h-auto w-full max-w-2xl text-[10px]">
        <title id="metric-curve-title">{`${spec.label}, run by run`}</title>
        <desc id="metric-curve-desc">{desc}</desc>
        <g className="text-border">
          <line x1={PAD.left} x2={W - PAD.right} y1={y(lo)} y2={y(lo)} stroke="currentColor" />
          <line x1={PAD.left} x2={W - PAD.right} y1={y(hi)} y2={y(hi)} stroke="currentColor" strokeDasharray="2 3" />
        </g>
        <g className="fill-current text-muted-foreground">
          <text x={PAD.left - 6} y={y(hi) + 3} textAnchor="end">{fmt(hi)}</text>
          <text x={PAD.left - 6} y={y(lo) + 3} textAnchor="end">{fmt(lo)}</text>
          <text x={x(0)} y={H - 4} textAnchor="start">{first.label}</text>
          <text x={x(points.length - 1)} y={H - 4} textAnchor="end">{last.label}</text>
        </g>
        <polyline points={line} fill="none" stroke="currentColor" strokeWidth={2} className="text-primary" />
        <g className="fill-current text-primary">
          {points.map((p, i) => (
            <circle key={`${p.label}-${i}`} cx={x(i)} cy={y(p.value)} r={2.5}>
              <title>{`${p.label}: ${fmt(p.value)}`}</title>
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

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

/** "3 Dec 08:49" (UTC, as the timestamps are recorded); text that is not a time stays as is. */
export function stamp(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
}
