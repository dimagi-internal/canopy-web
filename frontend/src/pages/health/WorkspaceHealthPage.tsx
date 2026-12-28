import { Fragment, useMemo, useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { clsx } from 'clsx'
import { ChevronDown, ChevronRight } from 'lucide-react'

import { Button, Chip, Segmented, Loading } from 'canopy-ui/ui'
import {
  getWorkspaceHealth, type AgentHealthOut, type AgentSetupHealthOut, type TopologyRunnerOut, type WorkspaceHealthOut,
} from '@/api/workspaces'
import { relativeAge } from '@/lib/relativeAge'
import { SetupSteps, StatusIcon } from '@/components/agents/AgentSetupChecklist'
import { AdminOnly, HealthViews } from './HealthViews'
import { RunnersTable } from '@/components/runners/RunnersTable'
import { useTreeRead } from './useTreeRead'
import { RepairAgentSection } from './RepairAgentSection'
import { useAgentSetup } from './useAgentSetup'
import { scopedPath } from '../../lib/scopedLinks'
import { Td, Th } from '@/components/DataTable'
import { SearchBox } from '@/components/SearchBox'

// WORKSPACE HEALTH: what is not set up right, across this workspace and every one
// below it. It renders; it never decides. Each agent's steps are its own setup
// checklist and its vault state is THE vault verdict, both computed by the server
// (`GET /api/workspaces/{slug}/health`), so this page and the agent's Settings
// page cannot disagree. Facts and states only — no urgency ranking.
//
// The checklists cost a few dozen reads per agent, so the table is read without
// them (`setup=false`) and shows at once; each row's Setup and Vault then fill in
// as `useAgentSetup` reads them a few agents at a time.

type AgentVault = AgentSetupHealthOut['vault']

type Filter = 'all' | 'done' | 'used' | 'setup' | AgentVault['state']

const FILTER_LABEL: Partial<Record<Filter, string>> = {
  all: 'All', setup: 'Steps left', missing: 'Secrets missing',
}

const VAULT_LABEL: Record<AgentVault['state'], { text: string; className: string }> = {
  complete: { text: 'All set', className: 'border-success/30 bg-success/10 text-success' },
  missing: { text: 'Secrets missing', className: 'border-warning/30 bg-warning/10 text-warning' },
}

export function WorkspaceHealthPage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const { data, error, forbidden } = useTreeRead(() => getWorkspaceHealth(slug, { setup: false }), slug)
  const { setup, failed, done } = useAgentSetup(slug, data ? data.agents.map((a) => a.slug) : null, slug)
  const health = useMemo(() => data && withSetup(data, setup, done), [data, setup, done])
  return (
    <div>
      <HealthViews title="Health" />
      {forbidden ? <AdminOnly what="workspace health" />
        : error ? <p className="text-[13px] text-destructive">{error}</p>
          : !health ? <Loading />
            : <Health health={health} failed={failed} />}
    </div>
  )
}

/** The table with each checklist read so far in its row, and the totals counted
 *  from them once every one is in (null until then). */
export function withSetup(health: WorkspaceHealthOut, setup: Record<string, AgentSetupHealthOut>,
                          done: boolean): WorkspaceHealthOut {
  const agents = health.agents.map((a) => (setup[a.slug] ? { ...a, ...setup[a.slug] } : a))
  if (!done) return { ...health, agents }
  const read = agents.filter((a) => a.left != null)
  const vault = (state: string) => read.filter((a) => a.vault?.state === state).length
  return {
    ...health, agents,
    totals: {
      ...health.totals,
      set_up: read.filter((a) => !a.left).length,
      needs_setup: read.filter((a) => a.left).length,
      vault_complete: vault('complete'),
      vault_missing: vault('missing'),
    },
  }
}

function Health({ health, failed }: { health: WorkspaceHealthOut; failed: ReadonlySet<string> }): JSX.Element {
  const [filter, setFilter] = useState<Filter>('all')
  const [q, setQ] = useState('')
  const [open, setOpen] = useState<string | null>(null)
  const t = health.totals
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase()
    return health.agents.filter((a) =>
      matches(a, filter)
      && (!needle || [a.name, a.slug, a.owner_email, a.workspace].some((s) => s.toLowerCase().includes(needle))))
  }, [health.agents, filter, q])
  const order = health.agents.find((a) => a.steps)?.steps
  const now = new Date()
  // A tile filters the agents table to what it counts and brings it into view.
  const show = (f: Filter) => () => {
    setFilter(f)
    document.getElementById('health-agents')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
  }

  return (
    <div className="space-y-6">
      <section aria-label="Summary" className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-8">
        <Tile label="Agents" value={t.agents} onClick={show('all')} />
        <Tile label="Used, 30 days" value={t.used_30d} hint="a turn, chat or message" onClick={show('used')} />
        <Tile label="Fully set up" value={t.set_up} onClick={show('done')} />
        <Tile label="With steps left" value={t.needs_setup} onClick={show('setup')} />
        <Tile label="Secrets all set" value={t.vault_complete} onClick={show('complete')} />
        <Tile label="Secrets missing" value={t.vault_missing} hint="a declared secret has no value" onClick={show('missing')} />
        <Tile label="Runners online" value={t.runners_online} hint={`of ${t.runners}`}
              onClick={() => document.getElementById('health-runners')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })} />
      </section>

      {health.open_stored_logins.length > 0 && (
        <section aria-label="Stored logins">
          <h2 className="mb-1 text-[13px] font-semibold text-foreground">Stored logins that work from any machine</h2>
          <p className="text-[12px] text-muted-foreground" data-testid="open-stored-logins">
            These agents' long-lived canopy logins need no machine's signature. Uses in 30 days:{' '}
            {health.open_stored_logins.map((a, i) => (
              <Fragment key={a.slug}>
                {i > 0 && ', '}
                <Link to={scopedPath(a.workspace, `/agents/${a.slug}/settings#canopy-login`)}
                      className="text-foreground hover:underline">{a.name}</Link>{' '}{a.uses_30d}
              </Fragment>
            ))}.
          </p>
        </section>
      )}

      <RepairAgentSection slug={health.root} />

      <section aria-label="Workspaces">
        <h2 className="mb-2 text-[13px] font-semibold text-foreground">Workspaces</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="health-workspaces">
            <thead className="text-left text-muted-foreground">
              <tr><Th>Workspace</Th><Th density="none">Agents</Th></tr>
            </thead>
            <tbody className="divide-y divide-border">
              {health.workspaces.map((w) => (
                <tr key={w.slug}>
                  <Td density="cozy" style={{ paddingLeft: `${w.depth * 16}px` }}>
                    <Link to={scopedPath(w.slug, '/health')} className="text-foreground hover:underline">{w.name}</Link>
                    <span className="ml-1 font-mono text-muted-foreground">{w.slug}</span>
                  </Td>
                  <Td density="none" numeric><CountLink n={w.agents} to={scopedPath(w.slug, '/agents')} label="agents" /></Td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section aria-label="Agents" id="health-agents" className="scroll-mt-4">
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <h2 className="mr-2 text-[13px] font-semibold text-foreground">Agents</h2>
          <Segmented label="Show" value={filter in FILTER_LABEL ? filter : null} onChange={setFilter}
            options={(['all', 'setup', 'missing'] as const).map((f) => ({ value: f, label: FILTER_LABEL[f] }))} />
          {!(filter in FILTER_LABEL) && (
            <Chip pressed onPressedChange={() => setFilter('all')} data-testid="tile-filter">
              {filter === 'done' ? 'Fully set up' : filter === 'used' ? 'Used, 30 days' : `Vault: ${VAULT_LABEL[filter as AgentVault['state']].text}`} ×
            </Chip>
          )}
          <SearchBox label="Search agents" value={q} onChange={setQ} placeholder="Name, owner or workspace" className="ml-auto" />
        </div>
        <p className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
          {order && <span>Setup, in order: {order.map((st) => st.title).join(' · ')}.</span>}
          {(['done', 'todo', 'waiting', 'optional'] as const).map((st) => (
            <span key={st} className="inline-flex items-center gap-1"><StatusIcon status={st} />{st === 'todo' ? 'to do' : st}</span>
          ))}
          <span>Open a row for each step and its fix.</span>
        </p>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[1380px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="health-agents">
            <thead className="text-left text-muted-foreground">
              <tr>
                <Th>Agent</Th><Th density="none">Setup</Th>
                <Th density="none">Vault</Th><Th density="none">Owner</Th>
                <Th density="none">Workspace</Th><Th density="none">Last turn</Th>
                <Th density="none" align="right" title="Turns started in 30 days, and how many of those that finished failed or were lost">Turns, 30 days</Th>
                <Th density="none" align="right" title="People who asked it, chatted or messaged in 30 days">People</Th>
                <Th density="none" title="The runners its finished turns ran on in 30 days, and how many each">Ran on</Th>
                <Th density="none" title="Open sessions, and when any of its sessions last did something">Sessions</Th>
                <Th density="none" align="right">Projects</Th>
                <Th density="none" align="right" title="Suggested or in progress">Open tasks</Th>
                <Th density="none" align="right" title="Open tasks with an unanswered ask, or parked on a person">Waiting on people</Th>
                <Th density="none" align="right">Skills</Th><Th density="none" align="right">Schedules</Th>
                <Th density="none" title="What people other than its admins may ask it to do (its published interface)">Who can use it</Th>
                <Th density="none" title="manual: its turns stop for a person's approval before acting or sending. auto: they run through.">Turn mode</Th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {rows.map((a) => (
                <Fragment key={a.slug}>
                  <tr className="cursor-pointer hover:bg-muted/50" data-agent={a.slug}
                      onClick={() => setOpen(open === a.slug ? null : a.slug)}>
                    <Td density="cozy">
                      <button type="button" aria-expanded={open === a.slug}
                              className="inline-flex items-center gap-1 text-left font-medium text-foreground">
                        {open === a.slug
                          ? <ChevronDown className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                          : <ChevronRight className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />}
                        {a.name}
                      </button>
                      <span className="ml-1 font-mono text-muted-foreground">{a.slug}</span>
                    </Td>
                    <td>
                      {a.steps ? (
                        <span className="inline-flex items-center gap-0.5" aria-label={`${a.left} steps left`}>
                          {a.steps.map((s) => <span key={s.key} title={`${s.title}: ${s.status}`}><StatusIcon status={s.status} /></span>)}
                          <span className="ml-1 whitespace-nowrap tabular-nums text-muted-foreground">{a.left ? `${a.left} left` : 'done'}</span>
                        </span>
                      ) : <Pending failed={failed.has(a.slug)} />}
                    </td>
                    <td>
                      {a.vault
                        ? <CellLink to={scopedPath(a.workspace, `/agents/${a.slug}/settings#credentials`)}><VaultBadge vault={a.vault} /></CellLink>
                        : <Pending failed={failed.has(a.slug)} />}
                    </td>
                    <Td density="none" tone="secondary">
                      {a.owner_email ? <a href={`mailto:${a.owner_email}`} onClick={stop} className="hover:underline">{a.owner_email}</a> : '—'}
                    </Td>
                    <Td density="none" tone="secondary" mono><CellLink to={scopedPath(a.workspace, '/health')}>{a.workspace}</CellLink></Td>
                    <Td density="none" tone="secondary">
                      {a.last_turn_at ? <CellLink to={scopedPath(a.workspace, `/agents/${a.slug}/turns`)}>{relativeAge(a.last_turn_at, now, { seconds: false })}</CellLink> : 'never'}
                    </Td>
                    <Td density="none" nowrap numeric align="right">
                      <CountLink n={a.turns_30d} to={scopedPath(a.workspace, `/agents/${a.slug}/turns`)} label="turns" />
                      {a.failed_30d > 0 && <span className="text-destructive"> · {a.failed_30d} failed</span>}
                    </Td>
                    <Td density="none" tone="secondary" numeric align="right">{a.people_30d || '—'}</Td>
                    <Td density="none" tone="secondary" nowrap data-testid="ran-on">
                      {a.ran_on.length === 0 ? '—' : a.ran_on.map((r, i) => (
                        <span key={r.name} title={`${r.kind || 'runner'} · ${r.turns} turn${r.turns === 1 ? '' : 's'}`}>
                          {i > 0 && ' · '}{r.name} <span className="tabular-nums text-muted-foreground">{r.turns}</span>
                        </span>
                      ))}
                    </Td>
                    <Td density="none" tone="secondary" nowrap title="Open the row for its latest sessions">
                      {a.active_sessions ? <span className="text-foreground">{a.active_sessions} open</span> : '0 open'}
                      {a.last_session_at && <span className="text-muted-foreground"> · {relativeAge(a.last_session_at, now, { seconds: false })}</span>}
                    </Td>
                    <Td density="none" numeric align="right">
                      <CountLink n={a.projects} to={scopedPath(a.workspace, `/agents/${a.slug}/projects`)} label="projects" />
                    </Td>
                    <Td density="none" numeric align="right">
                      <CountLink n={a.open_tasks} to={scopedPath(a.workspace, `/agents/${a.slug}/tasks`)} label="open tasks" />
                    </Td>
                    <Td density="none" numeric align="right">
                      <CountLink n={a.waiting_tasks} to={scopedPath(a.workspace, `/agents/${a.slug}/tasks`)} label="tasks waiting on people" />
                    </Td>
                    <Td density="none" numeric align="right"><CountLink n={a.skills} to={scopedPath(a.workspace, `/agents/${a.slug}/skills`)} label="skills" /></Td>
                    <Td density="none" numeric align="right"><CountLink n={a.schedules} to={scopedPath(a.workspace, `/agents/${a.slug}/triggers`)} label="schedules" /></Td>
                    <Td density="none" tone="secondary" nowrap
                        title={a.access_lines.length ? `On its access list: ${a.access_lines.join('; ')}` : undefined}>
                      <CellLink to={scopedPath(a.workspace, `/agents/${a.slug}/settings#reach`)}>{whoCanUse(a)}</CellLink>
                    </Td>
                    <Td density="none" tone="secondary" nowrap>
                      <CellLink to={scopedPath(a.workspace, `/agents/${a.slug}/settings#running`)}>
                        {a.turn_mode === 'manual' ? 'Manual · asks first' : a.turn_mode === 'auto' ? 'Auto' : a.turn_mode}
                      </CellLink>
                    </Td>
                  </tr>
                  {open === a.slug && (
                    <tr><td colSpan={17} className="bg-muted/30 p-3"><AgentDetail agent={a} failed={failed.has(a.slug)} /></td></tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
          {rows.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">No agents match.</p>}
        </div>
      </section>

      <Runners runners={health.runners} workspace={health.root} />
    </div>
  )
}

/** "Who can use it" in words: its admins, plus whoever its access list names, and how many
 *  profiles (read mode, host sites) it publishes for the roles that cannot run the whole agent. */
export function whoCanUse(a: Pick<AgentHealthOut, 'capabilities' | 'access_lines'>): string {
  const parts = []
  if (a.access_lines.length) parts.push(`${a.access_lines.length} on its access list`)
  if (a.capabilities) parts.push(`${a.capabilities} profile${a.capabilities === 1 ? '' : 's'}`)
  return parts.length ? `Admins + ${parts.join(' · ')}` : 'Admins only'
}

function matches(a: AgentHealthOut, f: Filter): boolean {
  if (f === 'all') return true
  if (f === 'used') return a.turns_30d > 0 || a.people_30d > 0
  // A row whose checklist is not in yet matches no filter that reads it.
  if (f === 'done') return a.left === 0
  if (f === 'setup') return (a.left ?? 0) > 0
  return a.vault?.state === f
}

type RunnerRow = TopologyRunnerOut

/** The runners section: THE runner table (shared with Topology → Runners). */
function Runners({ runners, workspace }: { runners: readonly RunnerRow[]; workspace: string }): JSX.Element {
  return (
    <section aria-label="Runners" id="health-runners" className="scroll-mt-4">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h2 className="text-[13px] font-semibold text-foreground">Runners</h2>
        <Link to={scopedPath(workspace, '/settings/topology/runners')} className="text-[12px] text-primary hover:underline">
          Routing and drills
        </Link>
      </div>
      <RunnersTable runners={runners} workspace={workspace} />
    </section>
  )
}

// A link inside a row that opens on click must not also toggle the row.
const stop = (e: { stopPropagation: () => void }) => e.stopPropagation()

/** A count that opens the page it counts; a zero is just a zero. */
function CountLink({ n, to, label }: { n: number; to: string; label: string }): JSX.Element {
  if (!n) return <span className="text-muted-foreground">0</span>
  return (
    <Link to={to} onClick={stop} aria-label={`${n} ${label}`}
          className="text-primary hover:underline">{n}</Link>
  )
}

/** A cell's value that opens where it is set. */
function CellLink({ to, children }: { to: string; children: ReactNode }): JSX.Element {
  return <Link to={to} onClick={stop} className="hover:underline">{children}</Link>
}

/** A row's Setup or Vault while its checklist is still being read. */
function Pending({ failed }: { failed: boolean }): JSX.Element {
  return failed
    ? <span className="text-destructive" title="Its checklist could not be read; reload to try again">not loaded</span>
    : <span className="text-muted-foreground" aria-label="loading">…</span>
}

function Tile({ label, value, hint, onClick }: { label: string; value: number | null | undefined; hint?: string; onClick: () => void }): JSX.Element {
  return (
    <Button onClick={onClick}
            variant="outline" className="text-left">
      <div className="text-[11px] text-muted-foreground">{label}{hint && <span> · {hint}</span>}</div>
      <div className="text-lg font-semibold tabular-nums text-foreground">{value ?? <span className="text-muted-foreground" aria-label="loading">…</span>}</div>
    </Button>
  )
}

function VaultBadge({ vault: v }: { vault: AgentVault }): JSX.Element {
  const label = VAULT_LABEL[v.state]
  const extra = v.missing.length
  return (
    <span className="inline-flex items-center gap-1">
      <span className={clsx('rounded border px-1.5 py-0.5 text-[11px]', label.className)}>{label.text}</span>
      {v.state === 'missing' && <span className="text-muted-foreground">{extra} to add</span>}
      {v.machines_waiting.length > 0 && <span className="text-muted-foreground">{v.machines_waiting.length} machine waiting</span>}
    </span>
  )
}

/** Mail the owner what is left, with the link to the agent's settings. */
export function ownerMailto(agent: AgentHealthOut, origin: string): string {
  const left = (agent.steps ?? []).filter((s) => s.status === 'todo' || s.status === 'waiting')
  const lines = left.map((s) => `- ${s.title}: ${s.detail}${s.href ? `\n  ${s.href.startsWith('http') ? s.href : origin + s.href}` : ''}`)
  const body = [`${agent.name} has ${left.length} setup step${left.length === 1 ? '' : 's'} left:`, '', ...lines, '',
    `Its settings: ${origin}/w/${agent.workspace}/agents/${agent.slug}/settings`].join('\n')
  return `mailto:${encodeURIComponent(agent.owner_email)}?subject=${encodeURIComponent(`Finish setting up ${agent.name}`)}&body=${encodeURIComponent(body)}`
}

function AgentDetail({ agent, failed }: { agent: AgentHealthOut; failed: boolean }): JSX.Element {
  const v = agent.vault
  if (!agent.steps || !v) {
    return (
      <p className="text-[12px] text-muted-foreground">
        {failed ? 'Its setup checklist could not be read; reload to try again.' : 'Reading its setup checklist…'}
      </p>
    )
  }
  return (
    <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
      <div className="rounded-lg border border-border bg-card">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2 text-[12px]">
          <span className="text-muted-foreground">
            <span className="font-semibold text-foreground">Setup</span> — the same steps as its{' '}
            <Link to={scopedPath(agent.workspace, `/agents/${agent.slug}/settings`)} className="text-primary hover:underline">Settings page</Link>.
          </span>
          {!agent.can_fix && (agent.left ?? 0) > 0 && (
            agent.owner_email
              ? <a href={ownerMailto(agent, window.location.origin)} className="text-primary hover:underline" data-testid="send-to-owner">
                  Only its owner or an admin can fix this — email {agent.owner_email}
                </a>
              : <span className="text-muted-foreground">It has no owner; a workspace owner can take it over.</span>
          )}
        </div>
        <SetupSteps steps={agent.steps} canFix={agent.can_fix} />
      </div>
      <div className="rounded-lg border border-border bg-card p-3 text-[12px]">
        <p className="mb-2 font-semibold text-foreground">Secrets · in the canopy-web vault</p>
        {v.refs.length === 0 ? <p className="text-muted-foreground">Declares no secrets.</p> : (
          <div className="overflow-x-auto">
            <table className="w-full">
              <tbody className="divide-y divide-border">
                {v.refs.map((r) => (
                  <tr key={r.name}>
                    <Td mono>{r.name}</Td>
                    <Td density="none" align="right" className={r.status === 'missing' ? 'text-destructive' : 'text-foreground-secondary'}>
                      {REF_LABEL[r.status]}
                    </Td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {v.machines_waiting.length > 0 && (
          <p className="mt-2 text-muted-foreground">Waiting to be let in: {v.machines_waiting.join(', ')}</p>
        )}
        <RecentSessions agent={agent} />
      </div>
    </div>
  )
}

/** Its latest sessions — only those the viewer may open (the server filters). */
function RecentSessions({ agent }: { agent: AgentHealthOut }): JSX.Element {
  const now = new Date()
  return (
    <div className="mt-4 border-t border-border pt-3" data-testid="recent-sessions">
      <p className="mb-1 font-semibold text-foreground">Latest sessions</p>
      {agent.recent_sessions.length === 0
        ? <p className="text-muted-foreground">{agent.last_session_at ? 'None you can open.' : 'None yet.'}</p>
        : (
          <ul className="space-y-1">
            {agent.recent_sessions.map((s) => (
              <li key={s.id} className="flex items-baseline justify-between gap-2">
                <Link to={scopedPath(s.workspace, `/sessions/${s.id}`)} className="min-w-0 truncate text-primary hover:underline">
                  {s.title || 'Untitled session'}
                </Link>
                <span className="shrink-0 text-muted-foreground">
                  {s.active && <span className="mr-1 text-success">open ·</span>}{relativeAge(s.at, now, { seconds: false })}
                </span>
              </li>
            ))}
          </ul>
        )}
    </div>
  )
}

const REF_LABEL: Record<AgentVault['refs'][number]['status'], string> = {
  stored: 'in canopy-web',
  literal: 'plain value (not a secret)',
  local: 'minted per machine',
  missing: 'not stored anywhere',
}
