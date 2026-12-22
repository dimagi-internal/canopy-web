import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { MoreHorizontal } from 'lucide-react'
import {
  Button,
  CopyButton,
  Dialog,
  DialogContent,
  DialogTitle,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
  Segmented,
} from 'canopy-ui/ui'
import {
  copyRecipeRun,
  deleteRecipeRun,
  getRecipe,
  getRecipeRun,
  listRecipeRuns,
  shareRecipeRun,
  type RecipeDetail,
  type RecipeRun,
  type RecipeRunSummary,
} from '@/api/recipes'
import { errorText } from '@/api/problem'
import { withBase } from '@/lib/basePath'
import { scopedPath, useScopedPath } from '@/lib/scopedLinks'
import {
  Block,
  DiagnosisAndNext,
  ExactPrompt,
  MetricValues,
  RequestBubble,
  RunFiles,
  RunStatus,
  SkillChips,
  StartBadge,
  StepsList,
  UnitsTable,
  VerdictScorecard,
  runTitle,
  shortDate,
  sortArtifacts,
  specsFor,
} from './recipeParts'

/**
 * One run of a recipe, read top to bottom: its title and one line of what it found, its
 * metrics, the person's message exactly as sent (or a plain "none recorded") with the
 * exact prompt the agent received, what happened (its steps, and each unit with its
 * tools, files, session and exact prompt), and the output (results, scores, what it found
 * and what to change next). "Run again" and "Share" are secondary buttons and "Delete" is
 * in the "⋯" menu, each only where the API says the viewer may.
 */
export default function RecipeRunPage() {
  const { slug = '', extId = '', workspace = '' } = useParams()
  const [run, setRun] = useState<RecipeRun | null>(null)
  const [recipe, setRecipe] = useState<RecipeDetail | null>(null)
  const [runs, setRuns] = useState<RecipeRunSummary[]>([])
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    setRun(null)
    setError(null)
    Promise.all([getRecipeRun(extId), getRecipe(slug), listRecipeRuns(slug)])
      .then(([r, rec, rs]) => {
        if (!live) return
        setRun(r)
        setRecipe(rec)
        setRuns(rs)
      })
      .catch((e: unknown) => live && setError(errorText(e, 'Could not load the run')))
    return () => {
      live = false
    }
  }, [slug, extId, workspace])

  if (error) return <div className="mx-auto max-w-5xl p-6 text-sm text-destructive">Couldn’t load this run: {error}</div>
  if (!run || !recipe) return <div className="mx-auto max-w-5xl p-6 text-sm text-muted-foreground">Loading…</div>
  return <RunView run={run} recipe={recipe} runs={runs} onShared={(shared, token) => setRun({ ...run, shared, share_token: token })} />
}

export function RunView({
  run,
  recipe,
  runs,
  onShared,
}: {
  run: RecipeRun
  recipe: RecipeDetail
  runs: RecipeRunSummary[]
  onShared: (shared: boolean, token: string | null) => void
}) {
  const scoped = useScopedPath()
  const inputs = Object.entries(run.inputs ?? {})
  const specs = useMemo(() => specsFor(recipe.metrics, [run.headline]), [recipe.metrics, run.headline])
  const files = useMemo(() => sortArtifacts(run.run.artifacts ?? [], run.units.map((u) => u.unit)), [run.run.artifacts, run.units])
  const title = runTitle(run, runs)
  return (
    <div className="mx-auto max-w-5xl p-4 sm:p-6">
      <nav className="mb-2 text-[12px] text-muted-foreground">
        <Link className="hover:underline" to={scoped('/recipes')}>Recipes</Link>
        {' / '}
        <Link className="hover:underline" to={scoped(`/recipes/${recipe.slug}`)}>{recipe.title}</Link>
      </nav>
      <header className="mb-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <h1 className="break-words text-xl font-semibold">{title}</h1>
            <p className="m-0 mt-0.5 break-all font-mono text-[11px] text-muted-foreground" data-testid="run-ext-id">{run.ext_id}</p>
          </div>
          <RunActions run={run} runs={runs} onShared={onShared} />
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[12px] text-muted-foreground">
          <span>v{run.version}</span>
          <StartBadge start={run.start} buildsOn={run.builds_on} />
          <RunStatus status={run.status} />
          <span>
            started by {run.created_by || 'someone'} · {shortDate(run.created_at)} · on {run.agent}
          </span>
        </div>
        {run.summary_line && <p className="m-0 mt-3 text-[14px] text-foreground-secondary" data-testid="run-summary">{run.summary_line}</p>}
        <div className="mt-3">
          <MetricValues headline={run.headline} specs={specs} extras />
        </div>
      </header>

      <Block title="The request" id="run-request">
        <RequestBubble text={run.request_as_sent} by={run.request_as_sent_by} source={run.request_source} />
        {run.prompt_exact && run.prompt && <ExactPrompt text={run.prompt} testId="run-prompt" />}
        <details className="mt-3 text-[13px]">
          <summary className="cursor-pointer text-[12px] text-primary">How it was run</summary>
          <dl className="mt-2 space-y-2">
            <div>
              <dt className="text-muted-foreground">Start</dt>
              <dd className="m-0">
                {run.start === 'builds_on' ? (
                  <>
                    Given the outputs and diagnoses of{' '}
                    {run.builds_on.map((ext, i) => (
                      <span key={ext}>
                        {i > 0 && ', '}
                        <Link className="font-mono text-primary hover:underline" to={scoped(`/recipes/${recipe.slug}/runs/${ext}`)}>{ext}</Link>
                      </span>
                    ))}
                  </>
                ) : (
                  'Started fresh: no earlier runs were given to this run'
                )}
                {run.forked_from && (
                  <>
                    {' · copied from '}
                    <Link className="font-mono text-primary hover:underline" to={scoped(`/recipes/${recipe.slug}/runs/${run.forked_from}`)}>{run.forked_from}</Link>
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">Inputs</dt>
              <dd className="m-0">
                {inputs.length ? (
                  <pre className="whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]">{JSON.stringify(run.inputs, null, 2)}</pre>
                ) : (
                  'none'
                )}
              </dd>
            </div>
            {!run.prompt_exact && run.prompt && (
              <div>
                <dt className="text-muted-foreground">Prompt composed from version {run.version}</dt>
                <dd className="m-0">
                  <p className="m-0 mb-1 text-[12px] text-muted-foreground">
                    Built from the version’s prompt and this run’s inputs. Not recorded as the text the agent received.
                  </p>
                  <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px]" data-testid="composed-prompt">
                    {run.prompt}
                  </pre>
                </dd>
              </div>
            )}
          </dl>
        </details>
      </Block>

      <Block title="What happened" id="run-happened">
        <StepsList steps={run.run.steps} />
        {run.skills.length > 0 && (
          <div className="mt-3 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
            Tools and skills used <SkillChips skills={run.skills} />
          </div>
        )}
        <UnitsTable units={run.units} files={files.byUnit} sessionHref={(id) => scoped(`/sessions/${encodeURIComponent(id)}`)} />
      </Block>

      <Block title="The output" id="run-output">
        <RunFiles results={files.results} rest={files.rest} />
        <VerdictScorecard verdicts={run.run.verdicts} specs={specs} />
        <DiagnosisAndNext diagnosis={run.diagnosis} nextChange={run.next_change} />
      </Block>
    </div>
  )
}

function RunActions({ run, runs, onShared }: { run: RecipeRun; runs: RecipeRunSummary[]; onShared: (shared: boolean, token: string | null) => void }) {
  const [open, setOpen] = useState<'again' | 'share' | 'delete' | null>(null)
  if (!run.may_write && !run.may_delete) return null
  const close = () => setOpen(null)
  return (
    <div className="flex shrink-0 items-center gap-2">
      {run.may_write && (
        <>
          <Button size="sm" variant="outline" onClick={() => setOpen('again')}>Run again</Button>
          <Button size="sm" variant="outline" onClick={() => setOpen('share')}>Share</Button>
        </>
      )}
      {run.may_delete && (
        <DropdownMenu>
          <DropdownMenuTrigger
            aria-label="More actions"
            title="More actions"
            data-testid="run-more"
            className="flex min-h-11 min-w-11 items-center justify-center rounded-md border border-border bg-card text-foreground-secondary hover:bg-muted sm:min-h-8 sm:min-w-8"
          >
            <MoreHorizontal aria-hidden="true" className="size-4" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem className="text-destructive" onClick={() => setOpen('delete')}>Delete…</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
      {open === 'again' && <RunAgainDialog run={run} runs={runs} onClose={close} />}
      {open === 'share' && <ShareDialog run={run} onClose={close} onShared={onShared} />}
      {open === 'delete' && <DeleteDialog run={run} onClose={close} />}
    </div>
  )
}

const FIELD = 'rounded-md border border-input bg-background px-2 py-1 text-[13px] text-foreground'

/** A new attempt from this run: fresh, or building on earlier runs (this one by default). */
export function RunAgainDialog({ run, runs, onClose }: { run: RecipeRun; runs: RecipeRunSummary[]; onClose: () => void }) {
  const navigate = useNavigate()
  const scoped = useScopedPath()
  const [start, setStart] = useState<'fresh' | 'builds_on'>(run.start === 'builds_on' ? 'builds_on' : 'fresh')
  const [buildsOn, setBuildsOn] = useState<string[]>([run.ext_id])
  const [request, setRequest] = useState(run.request_as_sent)
  const [inputs, setInputs] = useState('{}')
  const [dispatch, setDispatch] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const earlier = runs.length ? runs : [run]

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    let parsed: Record<string, unknown> = {}
    try {
      parsed = inputs.trim() ? JSON.parse(inputs) : {}
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not an object')
    } catch {
      setError('Inputs must be a JSON object, like {"country": "Benin"}.')
      return
    }
    if (start === 'builds_on' && buildsOn.length === 0) {
      setError('Pick at least one run to build on, or start fresh.')
      return
    }
    setBusy(true)
    setError(null)
    try {
      const next = await copyRecipeRun(run.ext_id, {
        start,
        ...(start === 'builds_on' ? { builds_on: buildsOn } : {}),
        ...(request !== run.request_as_sent ? { request_as_sent: request } : {}),
        inputs: parsed,
        dispatch,
      })
      onClose()
      navigate(scoped(`/recipes/${next.recipe}/runs/${next.ext_id}`))
    } catch (err) {
      setError(errorText(err, 'Could not start the run'))
      setBusy(false)
    }
  }

  const toggle = (ext: string) =>
    setBuildsOn((cur) => (cur.includes(ext) ? cur.filter((x) => x !== ext) : [...cur, ext]))

  return (
    <Dialog open onOpenChange={(o: boolean) => !o && onClose()}>
      <DialogContent aria-modal="true" className="block w-[calc(100%-2rem)] max-w-lg bg-card p-4">
        <DialogTitle className="mb-3 text-sm font-semibold text-foreground">Run again</DialogTitle>
        <form onSubmit={submit} className="space-y-3 text-[13px]">
          <Segmented
            label="Start"
            value={start}
            onChange={setStart}
            options={[
              { value: 'fresh', label: 'Start fresh' },
              { value: 'builds_on', label: 'Build on earlier runs' },
            ]}
          />
          <p className="text-[12px] text-muted-foreground">
            {start === 'fresh'
              ? 'The new run gets nothing of earlier runs: a clean test of the prompt.'
              : 'The new run is given the outputs and diagnoses of the runs you pick, to extend and correct them.'}
          </p>
          {start === 'builds_on' && (
            <fieldset className="max-h-40 space-y-1 overflow-y-auto rounded-md border border-border p-2">
              <legend className="px-1 text-[12px] text-muted-foreground">Build on</legend>
              {earlier.map((r) => (
                <label key={r.ext_id} className="flex items-center gap-2">
                  <input type="checkbox" checked={buildsOn.includes(r.ext_id)} onChange={() => toggle(r.ext_id)} />
                  <span className="text-[12px]">{runTitle(r, earlier)}</span>
                  <span className="font-mono text-[11px] text-muted-foreground">{r.ext_id}</span>
                </label>
              ))}
            </fieldset>
          )}
          <label className="flex flex-col gap-1">
            Request
            <textarea className={`${FIELD} min-h-24`} value={request} onChange={(e) => setRequest(e.target.value)} />
          </label>
          <label className="flex flex-col gap-1">
            Inputs (JSON, merged over this run’s)
            <textarea className={`${FIELD} min-h-12 font-mono text-[12px]`} value={inputs} onChange={(e) => setInputs(e.target.value)} />
          </label>
          <label className="flex items-center gap-2">
            <input type="checkbox" checked={dispatch} onChange={(e) => setDispatch(e.target.checked)} />
            Start now ({run.agent} begins it right away)
          </label>
          {error && <p className="text-destructive" role="alert">{error}</p>}
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="ghost" onClick={onClose}>Cancel</Button>
            <Button type="submit" size="sm" disabled={busy}>{busy ? 'Starting…' : 'Create the run'}</Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  )
}

/** The public page a share token opens, on this deployment. */
export function sharePageUrl(workspace: string, token: string): string {
  return `${window.location.origin}${withBase(scopedPath(workspace, `/recipe-share/${encodeURIComponent(token)}`))}`
}

function ShareDialog({ run, onClose, onShared }: { run: RecipeRun; onClose: () => void; onShared: (shared: boolean, token: string | null) => void }) {
  const [token, setToken] = useState<string | null>(run.share_token ?? null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function act(action: 'rotate' | 'revoke') {
    setBusy(true)
    setError(null)
    try {
      const out = await shareRecipeRun(run.ext_id, action)
      setToken(out.share_token ?? null)
      onShared(out.shared, out.share_token ?? null)
    } catch (err) {
      setError(errorText(err, 'Could not change sharing'))
    } finally {
      setBusy(false)
    }
  }

  const url = token ? sharePageUrl(run.workspace, token) : null
  return (
    <Dialog open onOpenChange={(o: boolean) => !o && onClose()}>
      <DialogContent aria-modal="true" className="block w-[calc(100%-2rem)] max-w-lg bg-card p-4">
        <DialogTitle className="mb-2 text-sm font-semibold text-foreground">Share this run</DialogTitle>
        <p className="mb-3 text-[13px] text-muted-foreground">
          Anyone with the link sees the request, the steps, the skills used, the artifacts, the verdicts and the diagnosis.
          Never a session or the prompt.
        </p>
        {url ? (
          <div className="space-y-2 text-[13px]">
            <div className="flex items-center gap-2">
              <input readOnly aria-label="Share link" className={`${FIELD} flex-1 font-mono text-[12px]`} value={url} />
              <CopyButton text={url} variant="outline">Copy link</CopyButton>
            </div>
            <div className="flex gap-2">
              <Button size="sm" variant="outline" disabled={busy} onClick={() => act('rotate')}>New link</Button>
              <Button size="sm" variant="destructive" disabled={busy} onClick={() => act('revoke')}>Stop sharing</Button>
            </div>
          </div>
        ) : (
          <Button size="sm" disabled={busy} onClick={() => act('rotate')}>Create a link</Button>
        )}
        {error && <p className="mt-2 text-[13px] text-destructive" role="alert">{error}</p>}
      </DialogContent>
    </Dialog>
  )
}

function DeleteDialog({ run, onClose }: { run: RecipeRun; onClose: () => void }) {
  const navigate = useNavigate()
  const scoped = useScopedPath()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function confirm() {
    setBusy(true)
    setError(null)
    try {
      await deleteRecipeRun(run.ext_id)
      onClose()
      navigate(scoped(`/recipes/${run.recipe}`))
    } catch (err) {
      setError(errorText(err, 'Could not delete the run'))
      setBusy(false)
    }
  }

  return (
    <Dialog open onOpenChange={(o: boolean) => !o && onClose()}>
      <DialogContent aria-modal="true" className="block w-[calc(100%-2rem)] max-w-md bg-card p-4">
        <DialogTitle className="mb-2 text-sm font-semibold text-foreground">Delete {run.title?.trim() || run.ext_id}?</DialogTitle>
        <p className="mb-3 text-[13px] text-muted-foreground">
          The run goes, with its steps, artifacts and verdicts. Documents it links to outside canopy stay where they are.
        </p>
        {error && <p className="mb-2 text-[13px] text-destructive" role="alert">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" onClick={onClose}>Cancel</Button>
          <Button size="sm" variant="destructive" disabled={busy} onClick={confirm}>{busy ? 'Deleting…' : 'Delete the run'}</Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}
