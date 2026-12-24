import { useEffect, useState } from 'react'
import { Loading } from 'canopy-ui/ui'
import { useParams } from 'react-router-dom'
import { getSharedRecipeRun, type RecipeRunShared } from '@/api/recipes'
import { errorText } from '@/api/problem'
import { PublicHeader } from '@/components/PublicHeader'
import {
  Block,
  DiagnosisAndNext,
  MetricValues,
  RequestBubble,
  RunFiles,
  RunStatus,
  SkillChips,
  StepsList,
  UnitsTable,
  VerdictScorecard,
  shortDate,
  sortArtifacts,
  specsFor,
} from './recipeParts'

/**
 * One recipe run, shared by link: the same three blocks as the members' run page (the
 * request, what happened, the output), read-only, for whoever holds the token. The API
 * returns no session, prompt or state, and this page links none. Mounted in PublicLayout,
 * outside the app shell, so an anonymous visitor is not sent to sign in; the token is in
 * the path and `ws` makes the API 404 a run from another workspace.
 */
type State = { kind: 'loading' } | { kind: 'ready'; data: RecipeRunShared } | { kind: 'missing' } | { kind: 'error'; message: string }

export default function RecipeSharePage() {
  const { workspace = '', token = '' } = useParams()
  const [state, setState] = useState<State>({ kind: 'loading' })

  useEffect(() => {
    let live = true
    setState({ kind: 'loading' })
    getSharedRecipeRun(token, workspace)
      .then((data) => live && setState({ kind: 'ready', data }))
      .catch((e: unknown) => {
        if (!live) return
        const status = (e as { status?: number })?.status
        setState(status === 404 ? { kind: 'missing' } : { kind: 'error', message: errorText(e, 'Could not load this run') })
      })
    return () => {
      live = false
    }
  }, [token, workspace])

  if (state.kind !== 'ready') {
    return (
      <div className="flex min-h-screen flex-col bg-background text-foreground">
        <PublicHeader />
        <div className="mx-auto flex max-w-3xl flex-1 items-center justify-center px-6 text-center">
          {state.kind === 'loading' && <Loading />}
          {state.kind === 'missing' && (
            <div>
              <p className="text-foreground">This run isn’t available.</p>
              <p className="mt-1 text-sm text-muted-foreground">Sharing may have stopped, or the run may have been deleted.</p>
            </div>
          )}
          {state.kind === 'error' && <p className="text-destructive">{state.message}</p>}
        </div>
      </div>
    )
  }

  const d = state.data
  const specs = specsFor(d.metrics, [d.headline])
  const files = sortArtifacts(d.artifacts, d.units.map((u) => u.unit))
  return (
    <div className="min-h-screen bg-background text-foreground">
      <PublicHeader trail={d.recipe_title} />
      <main className="mx-auto max-w-4xl px-6 py-10">
        <header className="mb-8">
          <p className="mb-1 text-[11px] font-semibold uppercase tracking-[0.2em] text-primary">Recipe run</p>
          <h1 className="break-words text-2xl font-semibold">{d.title?.trim() || d.recipe_title}</h1>
          {d.title?.trim() && <p className="m-0 mt-0.5 text-[13px] text-muted-foreground">{d.recipe_title}</p>}
          <div className="mt-1 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
            <span className="break-all font-mono text-[11px]">{d.ext_id}</span>
            <span>v{d.version}</span>
            <RunStatus status={d.status} />
            <span>{shortDate(d.created_at)}</span>
          </div>
          <div className="mt-2">
            <MetricValues headline={d.headline} specs={specs} extras />
          </div>
        </header>

        <Block title="The request" id="shared-request">
          <RequestBubble text={d.request_as_sent} by={d.request_as_sent_by} source={d.request_source} />
        </Block>

        <Block title="What happened" id="shared-happened">
          <StepsList steps={d.steps} />
          {d.skills.length > 0 && (
            <div className="mt-3 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
              Tools and skills used <SkillChips skills={d.skills} />
            </div>
          )}
          <UnitsTable units={d.units} files={files.byUnit} />
        </Block>

        <Block title="The output" id="shared-output">
          <RunFiles results={files.results} rest={files.rest} />
          <VerdictScorecard verdicts={d.verdicts} specs={specs} />
          <DiagnosisAndNext diagnosis={d.diagnosis} nextChange={d.next_change} />
        </Block>
      </main>
    </div>
  )
}
