import { useEffect, useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { listAgentRoster, type AgentRosterRow } from '@/api/agents'
import { agentSummary } from '@/lib/agentSummary'
import { relativeAge } from '@/lib/relativeAge'
import { approvalModeHelp, approvalModeLabel } from '@/lib/vocabulary'
import { roleAllows } from '@/lib/workspaceRoles'
import { useWorkspaceRole } from '@/workspace/WorkspaceProvider'
import { useOperatorCheck } from '@/workspace/useOperatorCheck'
import { Input } from 'canopy-ui/ui'
import { scopedPath } from '../lib/scopedLinks'
import { PhoneLine, Td, Th, Tr } from '@/components/DataTable'
import { ActorChip } from '@/components/people/ActorChip'
import { WorkspaceBadge } from '@/components/WorkspaceBadge'
import { PageHeader } from '@/components/PageHeader'
import { CreateButton } from '@/components/CreateButton'
import { EmptyState, EmptyValue } from '@/components/EmptyState'

// The workspace's agents, one row each: who it is, what it is for (About: its
// description, two lines, the whole of it on hover), and what it is doing — open tasks,
// tasks waiting on you and open projects (each a link to the agent's tab that
// lists exactly those), and its turns (the last one and
// how it ended, and how many ran and failed this week). A table, so the fleet
// can be scanned; each row opens the agent's own workspace.

const FAILED = new Set(['failed', 'lost'])

/** Does the filter box's text match this agent? Its name, handle, description or owner. */
function matches(a: AgentRosterRow, q: string): boolean {
  if (!q) return true
  return [a.name, a.slug, a.description, a.owner_email].some((v) => v?.toLowerCase().includes(q))
}

/** When it last ran. A run that failed says so only to someone who runs the agents
 *  (failures are operator information); a member reads plain "when". */
function LastRun({ a, now, ops, title }: { a: AgentRosterRow; now: Date; ops: boolean; title?: boolean }) {
  if (!a.last_turn_at) return <EmptyValue title="No runs yet" />
  const failed = ops && FAILED.has(a.last_turn_status)
  return (
    <span
      className={failed ? 'text-destructive' : 'text-foreground-secondary'}
      title={title ? (ops ? `${a.last_turn_status} · ` : '') + new Date(a.last_turn_at).toLocaleString() : undefined}
    >
      {relativeAge(a.last_turn_at, now, { seconds: false })}
      {failed && ' · failed'}
    </span>
  )
}

function Avatar({ agent }: { agent: AgentRosterRow }) {
  return agent.avatar_url ? (
    <img src={agent.avatar_url} alt="" className="h-7 w-7 shrink-0 rounded-full border border-border object-cover" />
  ) : (
    <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/90 text-[12px] font-semibold text-primary-foreground">
      {(agent.name || agent.slug).slice(0, 1).toUpperCase()}
    </span>
  )
}

function Num({ n, warn }: { n: number; warn?: boolean }) {
  return (
    <span className={`tabular-nums ${n === 0 ? 'text-muted-foreground' : warn ? 'font-medium text-warning' : 'text-foreground'}`}>
      {n}
    </span>
  )
}

/** A count that opens the list it counts: the agent's own tab, filtered the
 *  same way the server counted it (`health._counts`, `_waiting_on_you`). */
function CountLink({ n, to, label, warn }: { n: number; to: string; label: string; warn?: boolean }) {
  return (
    <Link to={to} aria-label={`${n} ${label}`} className="hover:underline">
      <Num n={n} warn={warn} />
    </Link>
  )
}

export function AgentsPage() {
  const { workspace = '' } = useParams<{ workspace: string }>()
  const role = useWorkspaceRole(workspace)
  const canCreate = roleAllows(role, 'agent.work')
  // Runs this week, failures and approval mode are fleet health: the questions of
  // someone who RUNS the agents. A member's question is who each agent is and
  // what it is doing, so a member sees when each last ran, not whether it failed.
  // Hidden, not behind a toggle: a column you have to reveal is one nobody scans.
  // The columns follow this workspace's role; each row's figures follow the role in
  // that agent's own workspace (a child workspace's row can differ).
  const operatorIn = useOperatorCheck()
  const ops = operatorIn(workspace)
  const [agents, setAgents] = useState<AgentRosterRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [query, setQuery] = useState('')
  const q = query.trim().toLowerCase()
  const shown = useMemo(() => agents?.filter((a) => matches(a, q)) ?? null, [agents, q])

  useEffect(() => {
    let cancelled = false
    listAgentRoster()
      .then((rows) => !cancelled && setAgents(rows))
      .catch((err: unknown) => !cancelled && setError(err instanceof Error ? err.message : 'Failed to load agents'))
    return () => {
      cancelled = true
    }
  }, [workspace])

  const now = new Date()

  return (
    <div>
      <PageHeader
        title="Agents"
        subtitle={<>
          Every agent in this workspace and what it is doing. Ask one to start a session with it. New
          here?{' '}
          <Link to="/get-started" className="text-primary hover:underline">Get started</Link>.
        </>}
        actions={canCreate && (
          <CreateButton to={scopedPath(workspace, '/agents/new')}>New agent</CreateButton>
        )}
      />

      {error && <p className="text-sm text-destructive">{error}</p>}
      {!agents && !error && <p className="text-sm text-muted-foreground">Loading…</p>}

      {agents && agents.length > 0 && (
        <Input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Filter by name, description or owner"
          aria-label="Filter agents"
          className="mb-3 h-8 max-w-xs text-[13px]"
        />
      )}

      {shown && shown.length === 0 && agents && agents.length > 0 && (
        <p className="text-sm text-muted-foreground">No agents match “{query.trim()}”.</p>
      )}

      {shown && shown.length > 0 && (
        <div className="overflow-x-auto rounded border border-border">
          {/* Fixed on a phone, so the one visible column (the agent and its phone line)
              is the table's width instead of widening it. */}
          <table className="w-full table-fixed text-[13px] sm:table-auto">
            <thead className="bg-card text-left text-[11px] uppercase tracking-wide text-muted-foreground">
              <tr>
                <Th density="roomy">Agent</Th>
                <Th density="roomy" hideBelow="sm" title="What the agent is for (hover for its full description)">About</Th>
                <Th density="roomy" hideBelow="sm">Last run</Th>
                {ops && <Th density="roomy" hideBelow="sm" className="text-right" title="Runs in the last 7 days">Runs (7 days)</Th>}
                {ops && <Th density="roomy" hideBelow="sm" className="text-right" title="Failed or lost in the last 7 days">Failed</Th>}
                <Th density="roomy" hideBelow="sm" className="text-right" title="Open tasks on its board: its Tasks tab">Open</Th>
                <Th density="roomy" hideBelow="sm" className="text-right" title="Its open tasks waiting on you: its Tasks tab, Waiting on you">Waiting on you</Th>
                <Th density="roomy" hideBelow="sm" className="text-right" title="Open projects it leads or works on: its Projects tab">Projects</Th>
                {ops && <Th density="roomy" hideBelow="sm" title="Approval mode: whether the agent asks a person before outbound actions">Approval mode</Th>}
                <Th density="roomy" hideBelow="sm">Owner</Th>
              </tr>
            </thead>
            <tbody>
              {shown.map((a) => {
                const about = agentSummary(a.name, a.description)
                const rowOps = operatorIn(a.workspace)
                return (
                <Tr rule="top" top key={a.slug} className="hover:bg-card/60">
                  <Td density="roomy">
                    <div className="flex items-center justify-between gap-3">
                      <Link to={a.url} className="flex min-w-0 items-center gap-2.5">
                        <Avatar agent={a} />
                        <span className="truncate font-medium text-foreground hover:text-primary">{a.name}</span>
                      </Link>
                      {/* The agent's Overview with the Ask box focused (`?ask=1`,
                          the `?new=1` pattern Tasks and Projects use). `a.url` is the
                          agent page the server addressed (`/w/<ws>/agents/<slug>`). */}
                      <Link
                        to={`${a.url}/overview?ask=1`}
                        aria-label={`Ask ${a.name}`}
                        title={`Ask ${a.name}`}
                        className="shrink-0 rounded-md border border-border px-2 py-0.5 text-[12px] font-medium text-primary hover:bg-primary/10"
                      >
                        Ask
                      </Link>
                    </div>
                    <WorkspaceBadge workspace={a.workspace} className="ml-9 mt-0.5" />
                    {/* A phone's card: what it is for, then when it last ran and what
                        is open and waiting on you — the columns hidden below sm. */}
                    <PhoneLine className="ml-9" data-testid={`phone-line-${a.slug}`}>
                      {about && <span className="line-clamp-2 basis-full text-foreground-secondary" title={a.description}>{about}</span>}
                      <span>
                        Last run <LastRun a={a} now={now} ops={rowOps} />
                      </span>
                      <Link to={`${a.url}/tasks?tab=all`} className="hover:underline">{a.open_tasks} open</Link>
                      {a.waiting_on_you > 0 && (
                        <Link to={`${a.url}/tasks?tab=waiting`} className="font-medium text-warning hover:underline">
                          {a.waiting_on_you} waiting on you
                        </Link>
                      )}
                    </PhoneLine>
                  </Td>
                  <Td density="roomy" hideBelow="sm">
                    {about ? (
                      <span className="line-clamp-2 max-w-md whitespace-normal text-[12px] leading-snug text-foreground-secondary md:min-w-[16rem]"
                        title={a.description}>
                        {about}
                      </span>
                    ) : (
                      <span className="text-[12px] text-muted-foreground">No description yet</span>
                    )}
                  </Td>
                  <Td density="roomy" nowrap hideBelow="sm">
                    <LastRun a={a} now={now} ops={rowOps} title />
                  </Td>
                  {ops && <Td density="roomy" align="right" hideBelow="sm">{rowOps ? <Num n={a.turns_7d} /> : <EmptyValue />}</Td>}
                  {ops && (
                    <Td density="roomy" align="right" hideBelow="sm">
                      {!rowOps ? <EmptyValue /> : a.failed_7d ? <span className="tabular-nums font-medium text-destructive">{a.failed_7d}</span> : <Num n={0} />}
                    </Td>
                  )}
                  <Td density="roomy" align="right" hideBelow="sm">
                    <CountLink n={a.open_tasks} to={`${a.url}/tasks?tab=all`} label="open tasks" />
                  </Td>
                  <Td density="roomy" align="right" hideBelow="sm">
                    <CountLink n={a.waiting_on_you} to={`${a.url}/tasks?tab=waiting`} label="tasks waiting on you" warn />
                  </Td>
                  <Td density="roomy" align="right" hideBelow="sm">
                    <CountLink n={a.active_projects} to={`${a.url}/projects`} label="open projects" />
                  </Td>
                  {ops && (
                    <Td density="roomy" tone="secondary" nowrap hideBelow="sm" title={(rowOps && approvalModeHelp(a.turn_mode)) || undefined}>
                      {(rowOps && approvalModeLabel(a.turn_mode)) || <EmptyValue />}
                    </Td>
                  )}
                  <Td density="roomy" tone="secondary" hideBelow="sm">
                    {a.owner_email ? <ActorChip actor={{ kind: 'person', email: a.owner_email }} /> : <EmptyValue />}
                  </Td>
                </Tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {agents && agents.length === 0 && (
        <EmptyState
          title="No agents in this workspace"
          action={canCreate && (
            <CreateButton to={scopedPath(workspace, '/agents/new')}>New agent</CreateButton>
          )}
        >
          An agent is a persona with its own git repo, and it needs a runner online to do its runs.{' '}
          {!canCreate && 'Creating one needs the editor role in this workspace. '}
          <Link to="/guide#/w/:workspace/agents" className="text-primary hover:underline">Read more in the guide</Link>.
        </EmptyState>
      )}
    </div>
  )
}
