import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Segmented } from 'canopy-ui/ui'
import { getRecipe, listRecipeRuns, type RecipeDetail, type RecipeRunSummary, type RecipeVersion } from '@/api/recipes'
import { errorText } from '@/api/problem'
import { useScopedPath } from '@/lib/scopedLinks'
import { ScopeBadge } from './RecipesPage'
import {
  Block,
  FirstSentence,
  MetricCurve,
  MetricValues,
  RunStatus,
  StartBadge,
  formatValue,
  headlineNumber,
  runTitle,
  safeHref,
  shortDate,
  specsFor,
  stamp,
  type MetricSpec,
} from './recipeParts'

/**
 * One recipe, for someone who lands from a link: what it is for and where it stands, its
 * latest run and what is next, what it was captured from, its runs newest first (each a
 * card with the same metrics in the same order), one metric as a curve across runs, and
 * every version of its prompt with what changed.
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
  const specs = useMemo(() => specsFor(recipe.metrics, runs.map((r) => r.headline)), [recipe.metrics, runs])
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
        {recipe.standing?.trim() && (
          <section className="mt-3 rounded-lg border border-border bg-card px-3 py-2" aria-labelledby="recipe-standing">
            <h2 id="recipe-standing" className="text-[12px] font-semibold uppercase tracking-wide text-muted-foreground">Where it stands</h2>
            <p className="m-0 mt-1 whitespace-pre-wrap text-[14px] text-foreground">{recipe.standing}</p>
          </section>
        )}
        <p className="mt-1 text-[12px] text-muted-foreground">
          {recipe.skill && <><span className="font-mono">{recipe.skill}</span> · </>}
          {recipe.latest_version == null ? 'no version yet' : `version ${recipe.latest_version}`} · {runs.length}{' '}
          {runs.length === 1 ? 'run' : 'runs'}
          {recipe.agent && <> · runs on {recipe.agent}</>}
        </p>
      </header>

      {runs[0] && <LatestRun run={runs[0]} runs={runs} specs={specs} />}

      <MadeFrom madeFrom={recipe.made_from} />

      <Block title="Runs" id="recipe-runs">
        {runs.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">Not run yet.</p>
        ) : (
          <ol className="flex gap-3 overflow-x-auto pb-2" aria-label="Runs, newest first">
            {runs.map((r) => (
              <li key={r.ext_id} className="w-64 shrink-0 rounded-lg border border-border bg-card p-3">
                <RunCard run={r} runs={runs} specs={specs} versionChange={versionChanges.get(r.version) ?? ''} />
              </li>
            ))}
          </ol>
        )}
      </Block>

      <Curve runs={runs} specs={specs} />

      <Block title="Versions" id="recipe-versions">
        <Versions versions={recipe.versions} />
      </Block>
    </div>
  )
}

/** The newest run and what comes next, so a reader sees where things stand before the history. */
function LatestRun({ run, runs, specs }: { run: RecipeRunSummary; runs: RecipeRunSummary[]; specs: MetricSpec[] }) {
  const scoped = useScopedPath()
  return (
    <Block title="Latest run" id="recipe-latest">
      <div className="rounded-lg border border-border bg-card p-3 text-[13px]" data-testid="latest-run">
        <div className="flex flex-wrap items-baseline gap-2">
          <Link className="font-medium text-primary hover:underline" to={scoped(`/recipes/${run.recipe}/runs/${run.ext_id}`)}>
            {runTitle(run, runs)}
          </Link>
          <span className="text-[12px] text-muted-foreground">v{run.version} · {shortDate(run.created_at)}</span>
          <RunStatus status={run.status} />
        </div>
        <div className="mt-2">
          <MetricValues headline={run.headline} specs={specs} />
        </div>
        {run.next_change?.trim() && (
          <div className="mt-3">
            <h3 className="text-[12px] font-semibold text-muted-foreground">What’s next</h3>
            <FirstSentence text={run.next_change} className="text-foreground-secondary" />
          </div>
        )}
      </div>
    </Block>
  )
}

function RunCard({ run, runs, specs, versionChange }: { run: RecipeRunSummary; runs: RecipeRunSummary[]; specs: MetricSpec[]; versionChange: string }) {
  const scoped = useScopedPath()
  return (
    <article className="flex h-full flex-col gap-2 text-[13px]">
      <div>
        <Link className="font-medium text-primary hover:underline" to={scoped(`/recipes/${run.recipe}/runs/${run.ext_id}`)}>
          {runTitle(run, runs)}
        </Link>
        <div className="truncate font-mono text-[11px] text-muted-foreground" title={run.ext_id}>
          {run.ext_id} · v{run.version}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <StartBadge start={run.start} buildsOn={run.builds_on} />
        <RunStatus status={run.status} />
      </div>
      <p className="text-[12px] text-muted-foreground">
        {run.created_by || run.request_as_sent_by || 'someone'} · {shortDate(run.created_at)}
      </p>
      <MetricValues headline={run.headline} specs={specs} layout="rows" />
      {(run.summary_line || versionChange) && (
        <p className="line-clamp-2 text-[12px] text-foreground-secondary" title={run.summary_line || versionChange}>
          {run.summary_line || versionChange}
        </p>
      )}
    </article>
  )
}

/** One metric across runs, oldest first: the recipe's metrics any run reports as a number
 *  (a scalar or `{value}`), in the recipe's order. */
function Curve({ runs, specs }: { runs: RecipeRunSummary[]; specs: MetricSpec[] }) {
  const oldestFirst = useMemo(() => [...runs].reverse(), [runs])
  const options = useMemo(
    () => specs.filter((s) => oldestFirst.some((r) => headlineNumber(r.headline?.[s.key]) != null)),
    [oldestFirst, specs],
  )
  const [picked, setPicked] = useState<string | null>(null)
  const spec = options.find((s) => s.key === picked) ?? options[0]
  if (!spec) return null
  const points = oldestFirst.flatMap((r) => {
    const v = headlineNumber(r.headline?.[spec.key])
    return v == null ? [] : [{ label: `v${r.version} ${shortDate(r.created_at)}`, value: v }]
  })
  return (
    <Block title="Curve" id="recipe-curve">
      {options.length > 1 && (
        <Segmented
          label="Metric"
          size="xs"
          className="mb-2 flex-wrap"
          value={spec.key}
          options={options.slice(0, 6).map((s) => ({ value: s.key, label: s.label }))}
          onChange={setPicked}
        />
      )}
      <MetricCurve spec={spec} points={points} />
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
              <FirstSentence text={v.changes} className="mt-1 text-foreground-secondary" />
            ) : (
              <p className="mt-1 text-muted-foreground">No change noted.</p>
            )}
            <details className="mt-2">
              <summary className="cursor-pointer text-[12px] text-primary">Prompt</summary>
              <pre className="mt-1 max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]">{v.prompt}</pre>
            </details>
            {v.request_template && (
              <details className="mt-1">
                <summary className="cursor-pointer text-[12px] text-primary">How someone might ask for this</summary>
                <p className="m-0 mt-1 text-[12px] text-muted-foreground">A template, not a message anyone sent.</p>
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

/** What the recipe was captured from: its `made_from`, key by key, every item a readable line. */
function MadeFrom({ madeFrom }: { madeFrom: Record<string, unknown> }) {
  const scoped = useScopedPath()
  const entries = Object.entries(madeFrom ?? {})
  if (!entries.length) return null
  const sessionHref = (id: string) => scoped(`/sessions/${encodeURIComponent(id)}`)
  return (
    <Block title="Made from" id="recipe-made-from">
      <dl className="space-y-2 text-[13px]">
        {entries.map(([k, v]) => (
          <div key={k} className="grid gap-0.5 sm:grid-cols-[10rem_1fr] sm:gap-2">
            <dt className="text-muted-foreground">{k.replace(/_/g, ' ')}</dt>
            <dd className="m-0 min-w-0 break-words text-foreground-secondary"><MadeFromValue value={v} sessionHref={sessionHref} /></dd>
          </div>
        ))}
      </dl>
    </Block>
  )
}

function MadeFromValue({ value, sessionHref }: { value: unknown; sessionHref: (id: string) => string }) {
  if (Array.isArray(value)) {
    return (
      <ul className="list-disc space-y-0.5 pl-4">
        {value.map((item, i) => <li key={i}><MadeFromValue value={item} sessionHref={sessionHref} /></li>)}
      </ul>
    )
  }
  if (typeof value === 'string') {
    const href = safeHref(value)
    return href ? <a className="text-primary hover:underline" href={href} target="_blank" rel="noreferrer">{value}</a> : <>{value}</>
  }
  if (value && typeof value === 'object') return <MadeFromLine item={value as Record<string, unknown>} sessionHref={sessionHref} />
  return <>{formatValue(value)}</>
}

/** Keys an item's line shows bare, in this order; any other key reads "key: value". */
const BARE = ['at', 'by', 'name', 'title', 'what']

/** One captured item as a line: "3 Dec 08:49 · Lilianna Bagnoli · import of …", or a
 *  session ({id, agent, …}) as a link to it followed by what it covers. */
export function MadeFromLine({ item, sessionHref }: { item: Record<string, unknown>; sessionHref: (id: string) => string }) {
  const parts: ReactNode[] = []
  const id = typeof item.id === 'string' ? item.id : typeof item.session_id === 'string' ? item.session_id : ''
  const agent = typeof item.agent === 'string' ? item.agent : ''
  if (id) {
    parts.push(
      <Link key="id" className="text-primary hover:underline" to={sessionHref(id)}>
        {agent ? `${agent}’s session` : 'Session'}
      </Link>,
    )
  } else if (agent) {
    parts.push(agent)
  }
  const shown = new Set(['id', 'session_id', 'agent'])
  for (const k of BARE) {
    if (item[k] == null || item[k] === '') continue
    shown.add(k)
    parts.push(k === 'at' && typeof item.at === 'string' ? stamp(item.at) : formatValue(item[k]))
  }
  for (const [k, v] of Object.entries(item)) {
    if (shown.has(k) || v == null || v === '') continue
    parts.push(`${k.replace(/_/g, ' ')}: ${formatValue(v)}`)
  }
  return (
    <span>
      {parts.map((p, i) => (
        <span key={i}>
          {i > 0 && ' · '}
          {p}
        </span>
      ))}
    </span>
  )
}
