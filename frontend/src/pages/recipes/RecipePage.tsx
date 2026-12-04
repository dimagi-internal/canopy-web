import { useEffect, useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Segmented } from 'canopy-ui/ui'
import { getRecipe, listRecipeRuns, type RecipeDetail, type RecipeRunSummary, type RecipeVersion } from '@/api/recipes'
import { errorText } from '@/api/problem'
import { useScopedPath } from '@/lib/scopedLinks'
import { ScopeBadge } from './RecipesPage'
import {
  Block,
  HeadlineNumbers,
  MetricCurve,
  RunStatus,
  StartBadge,
  formatValue,
  metricNames,
  numericMetrics,
  safeHref,
  shortDate,
} from './recipeParts'

/**
 * One recipe: what it is for and what it was captured from, its runs newest first (each
 * a card: fresh or building on earlier runs, its headline numbers, one line of what it
 * found), one headline metric as a curve across runs, and every version of its prompt
 * with what changed. The page for seeing how a piece of repeatable AI work was iterated.
 */
export default function RecipePage() {
  const { slug = '', workspace = '' } = useParams()
  const [recipe, setRecipe] = useState<RecipeDetail | null>(null)
  const [runs, setRuns] = useState<RecipeRunSummary[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    setRecipe(null)
    setRuns(null)
    setError(null)
    Promise.all([getRecipe(slug), listRecipeRuns(slug)])
      .then(([r, rs]) => {
        if (!live) return
        setRecipe(r)
        setRuns(rs)
      })
      .catch((e: unknown) => live && setError(errorText(e, 'Could not load the recipe')))
    return () => {
      live = false
    }
  }, [slug, workspace])

  if (error) return <div className="mx-auto max-w-5xl p-6 text-sm text-destructive">Couldn’t load this recipe: {error}</div>
  if (!recipe || !runs) return <div className="mx-auto max-w-5xl p-6 text-sm text-muted-foreground">Loading…</div>
  return <RecipeView recipe={recipe} runs={runs} />
}

export function RecipeView({ recipe, runs }: { recipe: RecipeDetail; runs: RecipeRunSummary[] }) {
  const scoped = useScopedPath()
  const metrics = metricNames(recipe.metrics)
  const versionChanges = useMemo(() => new Map(recipe.versions.map((v) => [v.number, v.changes])), [recipe.versions])
  return (
    <div className="mx-auto max-w-5xl p-6">
      <nav className="mb-2 text-[12px] text-muted-foreground">
        <Link className="hover:underline" to={scoped('/recipes')}>Recipes</Link>
      </nav>
      <header className="mb-6">
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-2xl font-semibold">{recipe.title}</h1>
          <ScopeBadge recipe={recipe} />
        </div>
        {recipe.purpose && <p className="mt-1 text-[15px] text-foreground-secondary">{recipe.purpose}</p>}
        <p className="mt-1 text-[12px] text-muted-foreground">
          {recipe.skill && <><span className="font-mono">{recipe.skill}</span> · </>}
          {recipe.latest_version == null ? 'no version yet' : `version ${recipe.latest_version}`} · {runs.length}{' '}
          {runs.length === 1 ? 'run' : 'runs'}
          {recipe.agent && <> · runs on {recipe.agent}</>}
        </p>
      </header>

      <MadeFrom madeFrom={recipe.made_from} />

      <Block title="Runs" id="recipe-runs">
        {runs.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">Not run yet.</p>
        ) : (
          <ol className="flex gap-3 overflow-x-auto pb-2" aria-label="Runs, newest first">
            {runs.map((r) => (
              <li key={r.ext_id} className="w-64 shrink-0 rounded-lg border border-border bg-card p-3">
                <RunCard run={r} metrics={metrics} versionChange={versionChanges.get(r.version) ?? ''} />
              </li>
            ))}
          </ol>
        )}
      </Block>

      <Curve runs={runs} metrics={metrics} />

      <Block title="Versions" id="recipe-versions">
        <Versions versions={recipe.versions} />
      </Block>
    </div>
  )
}

function RunCard({ run, metrics, versionChange }: { run: RecipeRunSummary; metrics: string[]; versionChange: string }) {
  const scoped = useScopedPath()
  return (
    <article className="flex h-full flex-col gap-2 text-[13px]">
      <div className="flex items-center justify-between gap-2">
        <Link className="truncate font-mono text-[12px] font-medium text-primary hover:underline" to={scoped(`/recipes/${run.recipe}/runs/${run.ext_id}`)}>
          {run.ext_id}
        </Link>
        <span className="shrink-0 text-[12px] text-muted-foreground">v{run.version}</span>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <StartBadge start={run.start} buildsOn={run.builds_on} />
        <RunStatus status={run.status} />
      </div>
      <p className="text-[12px] text-muted-foreground">
        {run.created_by || run.request_as_sent_by || 'someone'} · {shortDate(run.created_at)}
      </p>
      <HeadlineNumbers headline={run.headline} metrics={metrics} />
      {(run.summary_line || versionChange) && (
        <p className="line-clamp-2 text-[12px] text-foreground-secondary" title={run.summary_line || versionChange}>
          {run.summary_line || versionChange}
        </p>
      )}
    </article>
  )
}

function Curve({ runs, metrics }: { runs: RecipeRunSummary[]; metrics: string[] }) {
  const oldestFirst = useMemo(() => [...runs].reverse(), [runs])
  const options = useMemo(() => numericMetrics(oldestFirst.map((r) => r.headline), metrics), [oldestFirst, metrics])
  const [picked, setPicked] = useState<string | null>(null)
  const metric = picked && options.includes(picked) ? picked : options[0]
  if (!metric) return null
  const points = oldestFirst
    .filter((r) => typeof r.headline?.[metric] === 'number')
    .map((r) => ({ label: `v${r.version} ${shortDate(r.created_at)}`, value: r.headline[metric] as number }))
  return (
    <Block title="Curve" id="recipe-curve">
      {options.length > 1 && (
        <Segmented
          label="Metric"
          size="xs"
          className="mb-2"
          value={metric}
          options={options.slice(0, 5).map((m) => ({ value: m, label: m.replace(/_/g, ' ') }))}
          onChange={setPicked}
        />
      )}
      <MetricCurve metric={metric} points={points} />
    </Block>
  )
}

function Versions({ versions }: { versions: readonly RecipeVersion[] }) {
  if (!versions.length) return <p className="text-[13px] text-muted-foreground">No version yet.</p>
  const newestFirst = [...versions].sort((a, b) => b.number - a.number)
  const byNumber = new Map(versions.map((v) => [v.number, v]))
  return (
    <ol className="space-y-3">
      {newestFirst.map((v) => {
        const prev = byNumber.get(v.number - 1)
        return (
          <li key={v.number} className="rounded-lg border border-border bg-card p-3 text-[13px]">
            <div className="flex flex-wrap items-baseline gap-2">
              <span className="font-semibold">v{v.number}</span>
              <span className="text-[12px] text-muted-foreground">
                {v.created_by} · {shortDate(v.created_at)}
              </span>
            </div>
            {v.changes ? (
              <p className="mt-1 whitespace-pre-wrap text-foreground-secondary">{v.changes}</p>
            ) : (
              <p className="mt-1 text-muted-foreground">No change noted.</p>
            )}
            <details className="mt-2">
              <summary className="cursor-pointer text-[12px] text-primary">Prompt</summary>
              <pre className="mt-1 max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]">{v.prompt}</pre>
            </details>
            {v.request_template && (
              <details className="mt-1">
                <summary className="cursor-pointer text-[12px] text-primary">Request template</summary>
                <pre className="mt-1 whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]">{v.request_template}</pre>
              </details>
            )}
            {prev && prev.prompt !== v.prompt && (
              <details className="mt-1">
                <summary className="cursor-pointer text-[12px] text-primary">Changes from v{prev.number}</summary>
                <LineDiff before={prev.prompt} after={v.prompt} />
              </details>
            )}
          </li>
        )
      })}
    </ol>
  )
}

/** A line diff of two prompts (longest common subsequence; prompts are short enough). */
export function diffLines(before: string, after: string): { kind: ' ' | '+' | '-'; text: string }[] {
  const a = before.split('\n')
  const b = after.split('\n')
  if (a.length * b.length > 250_000) {
    return [...a.map((text) => ({ kind: '-' as const, text })), ...b.map((text) => ({ kind: '+' as const, text }))]
  }
  const lcs: number[][] = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0))
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1])
    }
  }
  const out: { kind: ' ' | '+' | '-'; text: string }[] = []
  let i = 0
  let j = 0
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      out.push({ kind: ' ', text: a[i] })
      i++
      j++
    } else if (lcs[i + 1][j] >= lcs[i][j + 1]) {
      out.push({ kind: '-', text: a[i++] })
    } else {
      out.push({ kind: '+', text: b[j++] })
    }
  }
  while (i < a.length) out.push({ kind: '-', text: a[i++] })
  while (j < b.length) out.push({ kind: '+', text: b[j++] })
  return out
}

function LineDiff({ before, after }: { before: string; after: string }) {
  const lines = diffLines(before, after)
  return (
    <pre className="mt-1 max-h-96 overflow-auto rounded-md bg-muted p-2 text-[12px]" aria-label="Prompt changes">
      {lines.map((l, i) => (
        <div
          key={i}
          className={l.kind === '+' ? 'bg-success/10 text-success' : l.kind === '-' ? 'bg-destructive/10 text-destructive' : 'text-muted-foreground'}
        >
          {l.kind} {l.text}
        </div>
      ))}
    </pre>
  )
}

/** What the recipe was captured from: its `made_from`, key by key. */
function MadeFrom({ madeFrom }: { madeFrom: Record<string, unknown> }) {
  const entries = Object.entries(madeFrom ?? {})
  if (!entries.length) return null
  return (
    <Block title="Made from" id="recipe-made-from">
      <dl className="space-y-1.5 text-[13px]">
        {entries.map(([k, v]) => (
          <div key={k} className="grid grid-cols-[10rem_1fr] gap-2">
            <dt className="text-muted-foreground">{k.replace(/_/g, ' ')}</dt>
            <dd className="m-0 text-foreground-secondary"><MadeFromValue value={v} /></dd>
          </div>
        ))}
      </dl>
    </Block>
  )
}

function MadeFromValue({ value }: { value: unknown }) {
  if (Array.isArray(value)) {
    return (
      <ul className="list-disc space-y-0.5 pl-4">
        {value.map((item, i) => <li key={i}><MadeFromValue value={item} /></li>)}
      </ul>
    )
  }
  if (typeof value === 'string') {
    const href = safeHref(value)
    return href ? <a className="text-primary hover:underline" href={href} target="_blank" rel="noreferrer">{value}</a> : <>{value}</>
  }
  if (value && typeof value === 'object') return <span className="font-mono text-[12px]">{JSON.stringify(value)}</span>
  return <>{formatValue(value)}</>
}
