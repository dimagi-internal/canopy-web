import { useEffect, useRef, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Button, StatusBadge, Tabs, TabsContent, TabsList, TabsTrigger, Loading } from 'canopy-ui/ui'

import { BackLink } from '@/components/BackLink'
import { listAgents } from '@/api/agents'
import {
  getProductProblems, setProductAgent, setProductProject, type ProblemStatus, type ProductProblemOut, type ProductProblemsOut,
} from '@/api/products'
import { listProjects } from '@/api/work'
import { AgentPicker, AGENT_PICKER_CLASS } from '@/components/agents/AgentPicker'
import { EmptyState } from '@/components/EmptyState'
import { PageHeader } from '@/components/PageHeader'
import { projectPath } from '@/pages/work/projectContext'
import { useLoad } from '@/hooks/useLoad'
import { usePolled } from '@/hooks/usePolled'
import { scopedPath } from '@/lib/scopedLinks'
import { ConnectSteps, mayConnect } from './ConnectSteps'
import { fullName } from './problem'
import { ProblemTable, type Decision } from './ProblemTable'
import { reporting } from './reporting'

// ONE PRODUCT'S PROBLEMS: the kinds of error it reports, one row each however often they happen, who has each, and
// whether canopy hears from the product at all. Never what an error said: canopy is not told.
// `docs/architecture/product-problems.md`.

const TABS: { status: ProblemStatus; label: string; empty: string }[] = [
  { status: 'open', label: 'Open', empty: '' },
  { status: 'fixed', label: 'Fixed', empty: 'Nothing has been fixed yet.' },
  { status: 'ignored', label: 'Ignored', empty: 'Nothing is ignored.' },
]
const POLL_MS = 30_000
/** While somebody is connecting the product and waits to see its test error arrive. */
const CONNECTING_POLL_MS = 5_000

export function ProductPage(): JSX.Element | null {
  const { workspace, slug } = useParams()
  return workspace && slug ? <Product key={slug} slug={slug} workspace={workspace} /> : null
}

/** The tab as the address says it: `?status=`, left out for the open problems. */
function useStatusInAddress(): [ProblemStatus, (status: ProblemStatus) => void] {
  const [search, setSearch] = useSearchParams()
  const status = TABS.find((t) => t.status === search.get('status'))?.status ?? 'open'
  const show = (next: ProblemStatus) => setSearch((was) => {
    const params = new URLSearchParams(was)
    if (next === 'open') params.delete('status')
    else params.set('status', next)
    return params
  }, { replace: true })
  return [status, show]
}

/** The product's page, read again on a timer. Each answer keeps the tab it is of and the change it was read after,
 *  so one tab's rows are never shown under another and a decided row stays shut until the list has caught up. */
function useProductProblems(slug: string, status: ProblemStatus) {
  const [change, setChange] = useState(0)
  const { data, error, refresh } = usePolled(
    async () => ({ status, change, page: await getProductProblems(slug, status) }),
    {
      ms: (last) => (!last.error && last.data?.page.state === 'never' ? CONNECTING_POLL_MS : POLL_MS),
      deps: [slug, status, change],
    })
  return {
    page: data?.page,
    /** The problems of `status`, or null until they have arrived. */
    listed: data?.status === status ? data.page.problems : null,
    /** The answer on screen was read after the last change made here. */
    caughtUp: data?.change === change,
    error,
    retry: refresh,
    /** Read again after a change; an answer asked for before it is dropped. */
    changed: () => setChange((n) => n + 1),
  }
}

type Loaded = ReturnType<typeof useProductProblems>

function Product({ slug, workspace }: { slug: string; workspace: string }): JSX.Element {
  const [status, show] = useStatusInAddress()
  const loaded = useProductProblems(slug, status)
  const { page } = loaded
  const heard = page && reporting(page)
  return (
    <div className="space-y-5" data-testid="product-page">
      <div>
        <BackLink to={scopedPath(workspace, '/pulse?view=products')}>Products</BackLink>
        <PageHeader title={page?.name ?? slug} subtitle="What is going wrong in this product, and who has it."
                    status={heard && <StatusBadge tone={heard.tone}>{heard.badge}</StatusBadge>} />
      </div>
      {!page && <NotLoaded error={loaded.error} onRetry={loaded.retry} />}
      {page && heard && (
        <>
          <p className="text-[13px] text-muted-foreground" data-testid="product-state"
             title={page.last_report_at ? `Last report ${new Date(page.last_report_at).toLocaleString()}` : undefined}>
            {heard.sentence}</p>
          <ResponsibleAgent page={page} onChanged={loaded.changed} />
          <RunFrom page={page} onChanged={loaded.changed} />
          <Problems page={page} loaded={loaded} status={status} onShow={show} />
          {mayConnect(page) && <ConnectSteps page={page} />}
        </>
      )}
    </div>
  )
}

function NotLoaded({ error, onRetry }: { error: Error | null; onRetry: () => Promise<void> }): JSX.Element {
  if (!error) return <Loading />
  return (
    <div role="alert" className="flex flex-wrap items-center gap-2 text-[13px] text-destructive">
      {error.message}
      <Button size="xs" variant="outline" onClick={() => void onRetry()}>Try again</Button>
    </div>
  )
}

const DONE: Record<ProblemStatus, string> = { open: 'reopened', fixed: 'marked fixed', ignored: 'ignored' }

/** The three tabs and the list under them. After a decision the row leaves the list, so this says what was done and
 *  gives the keyboard to the row that took its place. */
function Problems({ page, loaded, status, onShow }: {
  page: ProductProblemsOut; loaded: Loaded; status: ProblemStatus; onShow: (status: ProblemStatus) => void
}): JSX.Element {
  const { listed, caughtUp, error, changed, retry } = loaded
  const panel = useRef<HTMLDivElement>(null)
  const [leaving, setLeaving] = useState<{ ids: number[]; at: number } | null>(null)
  const [said, setSaid] = useState('')

  const decided = (problem: ProductProblemOut, decision: Decision) => {
    const at = listed?.findIndex((p) => p.id === problem.id) ?? 0
    setLeaving((was) => ({ ids: [...(was?.ids ?? []), problem.id], at }))
    setSaid(`${fullName(problem)} ${DONE[decision.status]}${decision.nextRelease ? ', from the next release' : ''}.`)
    changed()
  }
  useEffect(() => {
    if (!leaving || !caughtUp) return
    focusProblem(panel.current, leaving.at)
    setLeaving(null)
  }, [leaving, caughtUp])

  return (
    <section aria-label="Problems">
      <Tabs value={status} onValueChange={(next: ProblemStatus) => { setSaid(''); onShow(next) }}>
        <TabsList aria-label="Which problems">
          {TABS.map((t) => (
            <TabsTrigger key={t.status} value={t.status}>{t.label} {page[t.status].toLocaleString()}</TabsTrigger>
          ))}
        </TabsList>
        <p role="status" className="text-[12px] text-muted-foreground">{said}</p>
        {page.full && (
          <p className="text-[12px] text-warning">
            Canopy already holds as many problems of this product as it keeps, so a new kind may be missing here.</p>
        )}
        <TabsContent key={status} value={status} ref={panel} className="space-y-3">
          {(error || !listed) && <NotLoaded error={error} onRetry={retry} />}
          {listed && listed.length > 0 && (
            <ProblemTable page={page} problems={listed} status={status} leaving={leaving?.ids ?? []} onDecided={decided} />
          )}
          {listed && listed.length === 0 && <NoProblems page={page} status={status} />}
        </TabsContent>
      </Tabs>
    </section>
  )
}

/** Focus the problem at `at` (the last one when that is past the end), or the panel when none is left. Leaves alone a
 *  reader who has moved on to another part of the page. */
function focusProblem(panel: HTMLElement | null, at: number): void {
  const active = document.activeElement
  if (!panel || (active && active !== document.body && !panel.contains(active))) return
  const rows = panel.querySelectorAll<HTMLElement>('[data-problem-toggle]')
  const next = rows[Math.min(at, rows.length - 1)] ?? panel
  next.focus()
}

function NoProblems({ page, status }: { page: ProductProblemsOut; status: ProblemStatus }): JSX.Element {
  if (status !== 'open') return <EmptyState title={TABS.find((t) => t.status === status)?.empty} />
  return (
    <EmptyState title={reporting(page).emptyTitle}>
      {page.state === 'never' && mayConnect(page) && 'Follow the steps below, and its errors appear here.'}
    </EmptyState>
  )
}

function ResponsibleAgent({ page, onChanged }: { page: ProductProblemsOut; onChanged: () => void }): JSX.Element {
  const [editing, setEditing] = useState(false)
  const change = useRef<HTMLButtonElement>(null)
  const close = () => { setEditing(false); change.current?.focus() }
  return (
    <div className="space-y-2 text-[13px]" data-testid="product-responsible">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">Responsible agent</span>
        <span className={page.responder ? 'text-foreground' : 'text-warning'}>
          {page.responder?.name ?? 'None: new problems wait here'}</span>
        {page.may_manage && (
          <Button ref={change} size="xs" variant="ghost" aria-expanded={editing} onClick={() => setEditing(!editing)}>
            Change</Button>
        )}
      </div>
      {editing && <ChooseAgent page={page} onCancel={close} onSaved={() => { close(); onChanged() }} />}
    </div>
  )
}

function ChooseAgent({ page, onCancel, onSaved }: {
  page: ProductProblemsOut; onCancel: () => void; onSaved: () => void
}): JSX.Element {
  const [chosen] = useState(page.responder_chosen ? page.responder?.slug ?? '' : '')
  const [agent, setAgent] = useState(chosen)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState('')
  const { data, error } = useLoad(() => listAgents({ limit: 200 }), [])
  const save = async () => {
    setSaving(true); setErr('')
    try { await setProductAgent(page.product, agent); onSaved() }
    catch (e) { setErr((e as Error).message); setSaving(false) }
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      {data && (
        <AgentPicker label="Responsible agent" agents={data.items.map((a) => ({ ...a, name: a.name || a.slug }))}
                     value={agent} onChange={setAgent} disabled={saving}
                     placeholder="Canopy’s default" empty="No agent here can take a product’s problems yet." />
      )}
      {!data && !error && <Loading inline />}
      <Button size="xs" disabled={!data || saving || agent === chosen} onClick={() => void save()}>Save</Button>
      <Button size="xs" variant="ghost" disabled={saving} onClick={onCancel}>Cancel</Button>
      {(err || error) && <span role="alert" className="text-destructive">{err || error?.message}</span>}
    </div>
  )
}

/** The project the product is looked after from: what Canopy Brain finds to fix in the product is on its list. */
function RunFrom({ page, onChanged }: { page: ProductProblemsOut; onChanged: () => void }): JSX.Element | null {
  const [editing, setEditing] = useState(false)
  const change = useRef<HTMLButtonElement>(null)
  const close = () => { setEditing(false); change.current?.focus() }
  if (!page.project && !page.may_manage) return null
  return (
    <div className="space-y-2 text-[13px]" data-testid="product-project">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">Looked after in</span>
        {page.project
          ? <Link className="text-foreground underline" to={projectPath(page.workspace, page.project.handle)}>{page.project.name}</Link>
          : <span className="text-foreground">No project: what Canopy Brain finds to fix here stays with whoever it affects</span>}
        {page.may_manage && (
          <Button ref={change} size="xs" variant="ghost" aria-expanded={editing} aria-label="Change the project"
                  onClick={() => setEditing(!editing)}>Change</Button>
        )}
      </div>
      {editing && <ChooseProject page={page} onCancel={close} onSaved={() => { close(); onChanged() }} />}
    </div>
  )
}

function ChooseProject({ page, onCancel, onSaved }: {
  page: ProductProblemsOut; onCancel: () => void; onSaved: () => void
}): JSX.Element {
  const [chosen] = useState(page.project?.handle ?? '')
  const [project, setProject] = useState(chosen)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState('')
  const { data, error } = useLoad(() => listProjects('open', page.workspace), [page.workspace])
  const choices = (data ?? []).filter((p) => p.workspace === page.workspace && p.visibility === 'workspace')
  const save = async () => {
    setSaving(true); setErr('')
    try { await setProductProject(page.product, project); onSaved() }
    catch (e) { setErr((e as Error).message); setSaving(false) }
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      {data && (
        <select aria-label="Project" className={AGENT_PICKER_CLASS} value={project} disabled={saving}
                onChange={(e) => setProject(e.target.value)}>
          <option value="">No project</option>
          {page.project && !choices.some((p) => p.handle === chosen) && <option value={chosen}>{page.project.name}</option>}
          {choices.map((p) => <option key={p.handle} value={p.handle}>{p.name}</option>)}
        </select>
      )}
      {!data && !error && <Loading inline />}
      <Button size="xs" disabled={!data || saving || project === chosen} onClick={() => void save()}>Save</Button>
      <Button size="xs" variant="ghost" disabled={saving} onClick={onCancel}>Cancel</Button>
      {(err || error) && <span role="alert" className="text-destructive">{err || error?.message}</span>}
    </div>
  )
}
