import { useEffect, useState, type JSX, type ReactNode } from 'react'
import { Link, useOutletContext, useSearchParams } from 'react-router-dom'
import { listTasks, type Task } from '@/api/work'
import { listSessions, type ChatSession } from '@/api/chat'
import { AskAgentBox } from '@/components/agents/AskAgentBox'
import { PageHeader } from '@/components/PageHeader'
import { ActorChip } from '@/components/people/ActorChip'
import { StateDot } from '@/components/sessions/StateDot'
import { sessionDisplay } from '@/components/sessions/sessionDisplay'
import { scopedPath } from '@/lib/scopedLinks'
import { shortAge, yoursFirst } from '@/pages/ide/ideTree'
import { sessionLabel } from '@/pages/ide/SessionTree'
import { statusWord } from '@/lib/statusWords'
import type { AgentOutletContext } from '../AgentWorkspacePage'

/** How many of each list the Overview shows; the full list is one link away. */
const SHOWN = 5
/** How many of the agent's sessions are read to pick the shown ones from. The server
 *  ranks its list its own way (running first), so the first SHOWN of it are not the
 *  first SHOWN in /ide's order: read a window, order it as /ide does, then cut. */
const WINDOW = 50

/**
 * The agent page's landing tab: what the agent is for, who owns it, a box to ask it
 * for something, its recent sessions, and what of its work is waiting on you. A
 * newcomer reaching `/agents/<slug>` lands here, so the page says what the agent
 * does and how to reach it before any of its operator tabs.
 */
export function AgentOverviewSection(): JSX.Element {
  const { agent, waiting: waitingCount } = useOutletContext<AgentOutletContext>()
  const [params, setParams] = useSearchParams()
  // `?ask=1` (the Agents list's Ask) opens with the cursor in the box; the param is
  // dropped once read, as `?new=1` is on Tasks and Projects.
  const [focusAsk] = useState(params.get('ask') === '1')
  useEffect(() => {
    if (params.get('ask') !== '1') return
    setParams((p) => { const n = new URLSearchParams(p); n.delete('ask'); return n }, { replace: true })
  }, [params, setParams])

  const [sessions, setSessions] = useState<{ slug: string; rows: ChatSession[] } | null>(null)
  const [waiting, setWaiting] = useState<{ slug: string; rows: Task[] } | null>(null)
  useEffect(() => {
    let live = true
    const slug = agent.slug
    // /ide filtered to this agent, in its "your move first" order: the same read
    // (`reply`, so each row carries the server's verdict) and the same sort. Every
    // state, archived too: a recent session that has finished is still recent work.
    listSessions('all', { workspace: agent.workspace ?? undefined, agent: slug, reply: true, limit: WINDOW })
      .then((rows) => { if (live) setSessions({ slug, rows: [...rows].sort(yoursFirst).slice(0, SHOWN) }) })
      .catch(() => { if (live) setSessions({ slug, rows: [] }) })
    // The first few of the list the rail's Tasks badge counts (its `waiting`,
    // the number shown here): the same filter, pinned to the agent's workspace.
    listTasks({ agent: slug, waiting: 'me', limit: SHOWN }, agent.workspace ?? undefined)
      .then((rows) => { if (live) setWaiting({ slug, rows }) })
      .catch(() => { if (live) setWaiting({ slug, rows: [] }) })
    return () => {
      live = false
    }
  }, [agent.slug, agent.workspace])

  const sessionRows = sessions?.slug === agent.slug ? sessions.rows : null
  const waitingRows = waiting?.slug === agent.slug ? waiting.rows : null
  const now = new Date()

  return (
    <div className="max-w-4xl px-6 py-6">
      <PageHeader title={agent.name} className="mb-0" />
      {agent.description ? (
        <p className="mt-2 whitespace-pre-line text-[14px] leading-relaxed text-foreground-secondary">{agent.description}</p>
      ) : (
        <p className="mt-2 text-[13px] text-muted-foreground">No description yet.</p>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
        <span>Owner</span>
        {agent.owner ? (
          <ActorChip actor={{ kind: 'person', email: agent.owner.email, name: agent.owner.name }} />
        ) : (
          <span>—</span>
        )}
      </div>

      <div className="mt-6">
        <AskAgentBox agent={agent} autoFocus={focusAsk} />
      </div>

      <Block
        title="Waiting on you"
        count={waitingCount}
        more={agent.workspace
          ? { to: scopedPath(agent.workspace, `/agents/${encodeURIComponent(agent.slug)}/tasks?tab=waiting`), label: 'Open in Tasks' }
          : undefined}
      >
        {waitingRows == null ? (
          <Loading />
        ) : waitingRows.length === 0 ? (
          <Empty>Nothing from {agent.name} is waiting on you.</Empty>
        ) : (
          waitingRows.slice(0, SHOWN).map((t) => (
            <Row key={t.key}>
              <Link to={scopedPath(t.workspace, `/tasks/${t.key}`)} className="truncate text-foreground hover:text-primary">
                {t.title}
              </Link>
              <span className="shrink-0 text-[11px] text-muted-foreground">{t.key}</span>
            </Row>
          ))
        )}
      </Block>

      <Block
        title="Recent sessions"
        more={sessionRows?.length && agent.workspace
          ? { to: scopedPath(agent.workspace, `/sessions?agent=${encodeURIComponent(agent.slug)}`), label: 'All sessions' }
          : undefined}
      >
        {sessionRows == null ? (
          <Loading />
        ) : sessionRows.length === 0 ? (
          <Empty>No sessions with {agent.name} yet. Ask it something above to start one.</Empty>
        ) : (
          sessionRows.map((s) => {
            const shown = sessionDisplay(s)
            return (
              <Row key={s.id}>
                <span className="flex min-w-0 items-center gap-2">
                  <StateDot tone={shown.tone} title={statusWord('session', shown.label).label} />
                  <Link to={scopedPath(s.workspace, `/sessions/${s.id}`)} className="truncate text-foreground hover:text-primary">
                    {sessionLabel(s)}
                  </Link>
                </span>
                <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground" title={new Date(s.last_activity_at).toLocaleString()}>
                  {shortAge(s.last_activity_at, now)}
                </span>
              </Row>
            )
          })
        )}
      </Block>
    </div>
  )
}

function Block({ title, count, more, children }: {
  title: string
  count?: number
  more?: { to: string; label: string }
  children: ReactNode
}): JSX.Element {
  return (
    <section aria-label={title} className="mt-6">
      <div className="mb-1.5 flex items-baseline justify-between gap-3">
        <h2 className="text-sm font-semibold text-foreground">
          {title}
          {count ? <span className="ml-1.5 tabular-nums text-muted-foreground">{count}</span> : null}
        </h2>
        {more && (
          <Link to={more.to} className="text-[12px] text-muted-foreground hover:text-primary">
            {more.label} →
          </Link>
        )}
      </div>
      <div className="rounded border border-border">{children}</div>
    </section>
  )
}

function Row({ children }: { children: ReactNode }): JSX.Element {
  return (
    <div className="flex items-center justify-between gap-3 border-t border-border px-3 py-1.5 text-[13px] first:border-t-0">
      {children}
    </div>
  )
}

function Loading(): JSX.Element {
  return <p className="px-3 py-2 text-[13px] text-muted-foreground">Loading…</p>
}

function Empty({ children }: { children: ReactNode }): JSX.Element {
  return <p className="px-3 py-2 text-[13px] text-muted-foreground">{children}</p>
}
