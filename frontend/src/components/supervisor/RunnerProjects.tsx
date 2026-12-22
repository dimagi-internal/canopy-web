import { useState, type JSX } from 'react'
import clsx from 'clsx'
import type { AgentOut } from '@/api/agents'
import {
  addRunnerProject,
  deleteRunnerProjectRequest,
  listRunnerProjects,
  type RunnerAgentCode,
  type RunnerProjectRequest,
  type RunnerProjects as RunnerProjectsData,
} from '@/api/harness'
import { errorText } from '@/api/problem'
import { usePolled } from '@/hooks/usePolled'
import { Td, Tr } from '@/components/DataTable'
import { AgentPicker } from '@/components/agents/AgentPicker'

// "Add a repo to this runner" (canopy-web `runner_projects`): a laptop runs an
// agent in the emdash project named after it, and routing skips a laptop without
// one. Asking here puts the ask on the box's heartbeat; the box clones the repo
// under its own account, adds it in emdash, and reports back. These components
// show the ask until the box answers.

const POLL_MS = 5000

/** One runner's projects and asks, re-read every few seconds while one is pending. */
export function useRunnerProjects(runnerId: string | null): {
  data: RunnerProjectsData | null
  error: string | null
  reload: () => void
} {
  // Re-read every POLL_MS while an ask is pending (and not at all otherwise);
  // `usePolled` pauses on a hidden tab. The runner id rides with the result so a
  // switch to another runner never shows the previous one's projects.
  const { data, error, refresh } = usePolled(
    async (signal) => {
      const d = await listRunnerProjects(runnerId as string)
      return signal.aborted ? undefined : { runnerId, d }
    },
    {
      ms: ({ data: last }) => (last?.d.requests.some((r) => r.status === 'pending') ? POLL_MS : null),
      deps: [runnerId],
      enabled: Boolean(runnerId),
    },
  )
  return {
    data: data && data.runnerId === runnerId ? data.d : null,
    error: error ? errorText(error, 'could not load its projects') : null,
    reload: () => void refresh(),
  }
}

function StatusText({ request }: { request: RunnerProjectRequest }): JSX.Element {
  const label = request.status === 'pending' ? 'adding…' : request.status === 'added' ? 'added' : 'failed'
  return (
    <span
      className={clsx(
        'shrink-0 text-[11px]',
        request.status === 'added' && 'text-success',
        request.status === 'failed' && 'text-destructive',
        request.status === 'pending' && 'text-warning',
      )}
      data-testid={`runner-project-status-${request.name}`}
    >
      {label}
    </span>
  )
}

/** "Add it there now" for one (runner, agent) pair, and how the ask is going.
 *  Used wherever a laptop is shown lacking an agent's repo. */
export function AddAgentRepoButton({
  runnerId,
  agentSlug,
}: {
  runnerId: string
  agentSlug: string
}): JSX.Element {
  const { data, error, reload } = useRunnerProjects(runnerId)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const request = data?.requests.find((r) => r.name === agentSlug)
  const held = data?.projects.includes(agentSlug) ?? false
  const ask = () => {
    setBusy(true)
    setErr(null)
    addRunnerProject(runnerId, { agent: agentSlug })
      .then(reload)
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not ask it'))
      .finally(() => setBusy(false))
  }
  if (error) return <span className="text-[11px] text-muted-foreground">{error}</span>
  if (!data) return <span className="text-[11px] text-muted-foreground">…</span>
  if (held) return <span className="text-[11px] text-success" data-testid={`add-agent-repo-held-${runnerId}`}>has it now</span>
  return (
    <span className="inline-flex flex-wrap items-center gap-2" data-testid={`add-agent-repo-${runnerId}`}>
      {request && <StatusText request={request} />}
      {request?.status === 'failed' && request.detail && (
        <span className="text-[11px] text-destructive">{request.detail}</span>
      )}
      {data.can_add && request?.status !== 'pending' && (
        <button
          type="button"
          disabled={busy}
          onClick={ask}
          className="text-[12px] text-primary hover:underline disabled:opacity-50"
          data-testid={`add-agent-repo-go-${runnerId}`}
        >
          {request?.status === 'failed' ? 'Try again' : 'Add it there now'}
        </button>
      )}
      {!data.can_add && !request && (
        <span className="text-[11px] text-muted-foreground">only its owner or an administrator can ask it</span>
      )}
      {err && <span className="text-[11px] text-destructive">{err}</span>}
    </span>
  )
}

/** A laptop's emdash projects, every ask to add one, and (for its owner or an
 *  administrator) a form to add an agent's repo or any repo. */
export function RunnerProjects({
  runnerId,
  agents,
}: {
  runnerId: string
  agents?: readonly AgentOut[] | null
}): JSX.Element {
  const { data, error, reload } = useRunnerProjects(runnerId)
  const [agent, setAgent] = useState('')
  const [repoUrl, setRepoUrl] = useState('')
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  if (error) return <p className="text-[12px] text-destructive">{error}</p>
  if (!data) return <div className="h-6 w-48 animate-pulse rounded-md bg-muted" />

  const missing = (agents ?? []).filter((a) => !data.projects.includes(a.slug))
  const submit = (ask: { agent?: string; repoUrl?: string; name?: string }) => {
    setBusy(true)
    setErr(null)
    addRunnerProject(runnerId, ask)
      .then(() => { setAgent(''); setRepoUrl(''); setName(''); reload() })
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not ask it'))
      .finally(() => setBusy(false))
  }
  const forget = (r: RunnerProjectRequest) => {
    deleteRunnerProjectRequest(runnerId, r.id).then(reload).catch((e: unknown) =>
      setErr(e instanceof Error ? e.message : 'could not remove it'))
  }
  const input = 'h-7 rounded-md border border-input bg-background px-1.5 text-[12px] text-foreground'

  return (
    <div className="flex flex-col gap-2" data-testid="runner-projects">
      <p className="text-[12px] text-muted-foreground">
        Its emdash projects: {data.projects.length ? (
          <span className="font-mono text-foreground">{data.projects.join(', ')}</span>
        ) : 'none reported'}
        . A laptop takes an agent&rsquo;s work only with a project named after it.
      </p>
      {data.requests.length > 0 && (
        <table className="w-full text-[12px]">
          <tbody>
            {data.requests.map((r) => (
              <Tr rule="top" top key={r.id} data-testid={`runner-project-${r.name}`}>
                <Td density="compact-gutter" tone="foreground" mono>{r.name}</Td>
                <Td density="compact-gutter"><StatusText request={r} /></Td>
                <Td density="compact-gutter" tone="muted">
                  <span className="break-all">{r.detail || r.repo_url}</span>
                </Td>
                <Td align="right">
                  {data.can_add && (
                    <span className="inline-flex gap-2">
                      {r.status === 'failed' && (
                        <button type="button" className="text-primary hover:underline"
                          onClick={() => submit(r.agent ? { agent: r.agent } : { repoUrl: r.repo_url, name: r.name })}>
                          Retry
                        </button>
                      )}
                      <button type="button" className="text-muted-foreground hover:text-foreground"
                        onClick={() => forget(r)}>
                        {r.status === 'pending' ? 'Withdraw' : 'Clear'}
                      </button>
                    </span>
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </table>
      )}
      {data.can_add && (
        <div className="flex flex-col gap-1.5 rounded-md border border-border bg-card p-2">
          {missing.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[12px] text-muted-foreground">An agent&rsquo;s repo:</span>
              <AgentPicker agents={missing} value={agent} onChange={setAgent} className={input} withSlug
                placeholder="Pick an agent…" testId="runner-projects-agent"
                empty="Every agent you can see already has its repo on this runner." />
              <button type="button" disabled={busy || !agent} onClick={() => submit({ agent })}
                className="text-[12px] text-primary hover:underline disabled:opacity-50"
                data-testid="runner-projects-add-agent">
                Add
              </button>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[12px] text-muted-foreground">Any repo:</span>
            <input value={repoUrl} onChange={(e) => setRepoUrl(e.target.value)} placeholder="https://github.com/org/repo"
              className={clsx(input, 'min-w-0 flex-1')} data-testid="runner-projects-url" />
            <input value={name} onChange={(e) => setName(e.target.value)} placeholder="name (optional)"
              className={clsx(input, 'w-32')} data-testid="runner-projects-name" />
            <button type="button" disabled={busy || !repoUrl.trim()}
              onClick={() => submit({ repoUrl: repoUrl.trim(), name: name.trim() })}
              className="text-[12px] text-primary hover:underline disabled:opacity-50"
              data-testid="runner-projects-add-url">
              Add
            </button>
          </div>
          <p className="text-[11px] text-muted-foreground">
            The runner clones it with its own git sign-in, adds it to emdash, and reports back here. A repo that is
            not an agent&rsquo;s also needs to be one you use canopy in (your Settings → Opted-in repos) before work routes to it.
          </p>
        </div>
      )}
      {err && <p className="text-[12px] text-destructive" data-testid="runner-projects-error">{err}</p>}
    </div>
  )
}

/** "Agents on this computer": each agent this laptop serves, whether it has the
 *  agent's code, and — when it does not — two ways to set it up, both done by the
 *  runner itself: use a folder already on the computer (suggested from folders its
 *  owner already works in; the runner checks it is that agent's repo), or download
 *  a fresh copy. Until then the agent's work goes to another computer. */
export function RunnerAgentCodeList({ runnerId }: { runnerId: string }): JSX.Element | null {
  const { data, error, reload } = useRunnerProjects(runnerId)
  if (error) return <p className="text-[12px] text-destructive">{error}</p>
  if (!data) return <div className="h-6 w-48 animate-pulse rounded-md bg-muted" />
  const agents = data.agents ?? []
  if (!data.can_add) {
    return (
      <p className="text-[12px] text-muted-foreground" data-testid="runner-agent-code-readonly">
        Only its owner or an administrator can set up agents on this computer.
      </p>
    )
  }
  if (agents.length === 0) {
    return (
      <p className="text-[12px] text-muted-foreground" data-testid="runner-agent-code-none">
        No agent sends its work to this computer yet. Add it to an agent&rsquo;s routing first.
      </p>
    )
  }
  return (
    <div className="flex flex-col divide-y divide-border rounded-lg border border-border bg-card px-3"
      data-testid="runner-agent-code">
      {agents.map((a) => (
        <AgentCodeRow key={a.slug} runnerId={runnerId} agent={a}
          request={data.requests.find((r) => r.name === a.slug)} reload={reload} />
      ))}
    </div>
  )
}

function AgentCodeRow({
  runnerId,
  agent,
  request,
  reload,
}: {
  runnerId: string
  agent: RunnerAgentCode
  request: RunnerProjectRequest | undefined
  reload: () => void
}): JSX.Element {
  const [choosing, setChoosing] = useState(false)
  const [folder, setFolder] = useState(agent.suggested_folders[0] ?? '')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const pending = request?.status === 'pending'
  const ask = (path?: string) => {
    setBusy(true)
    setErr(null)
    addRunnerProject(runnerId, { agent: agent.slug, path })
      .then(() => { setChoosing(false); reload() })
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not ask it'))
      .finally(() => setBusy(false))
  }
  const input = 'h-7 min-w-0 flex-1 rounded-md border border-input bg-background px-1.5 font-mono text-[12px] text-foreground'
  return (
    <div className="flex flex-col gap-1.5 py-2" data-testid={`runner-agent-code-${agent.slug}`}>
      <div className="flex flex-wrap items-baseline gap-2">
        <span className="text-[13px] text-foreground">{agent.name}</span>
        {agent.ready ? (
          <span className="text-[12px] text-success" data-testid={`runner-agent-code-ready-${agent.slug}`}>Ready</span>
        ) : pending ? (
          <span className="text-[12px] text-warning">
            {request?.path ? `Checking ${request.path}…` : 'Downloading…'}
          </span>
        ) : (
          <span className="text-[12px] text-warning" data-testid={`runner-agent-code-missing-${agent.slug}`}>
            Not set up
          </span>
        )}
      </div>
      {!agent.ready && !pending && (
        <>
          <p className="m-0 text-[12px] text-muted-foreground">
            This computer doesn&rsquo;t have {agent.name}&rsquo;s code yet, so {agent.name}&rsquo;s work goes to
            another computer. Point it at a copy you already have, or download one.
          </p>
          {request?.status === 'failed' && request.detail && (
            <p className="m-0 text-[12px] text-destructive" data-testid={`runner-agent-code-failed-${agent.slug}`}>
              Last try: {request.detail}
            </p>
          )}
          {choosing ? (
            <div className="flex flex-col gap-1.5 rounded-md border border-border bg-muted/30 p-2">
              {agent.suggested_folders.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-[12px] text-muted-foreground">You work in:</span>
                  {agent.suggested_folders.map((f) => (
                    <button key={f} type="button" onClick={() => setFolder(f)}
                      className={clsx('rounded border px-1.5 font-mono text-[11px]',
                        f === folder ? 'border-primary text-primary' : 'border-border text-foreground-secondary')}
                      data-testid={`runner-agent-code-suggest-${agent.slug}`}>
                      {f}
                    </button>
                  ))}
                </div>
              )}
              <div className="flex flex-wrap items-center gap-1.5">
                <input value={folder} onChange={(e) => setFolder(e.target.value)}
                  placeholder={`/Users/you/Projects/${agent.slug}`} className={input}
                  data-testid={`runner-agent-code-folder-${agent.slug}`} />
                <button type="button" disabled={busy || !folder.trim()} onClick={() => ask(folder.trim())}
                  className="text-[12px] text-primary hover:underline disabled:opacity-50"
                  data-testid={`runner-agent-code-use-${agent.slug}`}>
                  Use this folder
                </button>
                <button type="button" onClick={() => setChoosing(false)}
                  className="text-[12px] text-muted-foreground hover:text-foreground">
                  Cancel
                </button>
              </div>
              <p className="m-0 text-[11px] text-muted-foreground">
                The full path on this computer. The runner checks the folder holds {agent.name}&rsquo;s repo
                (<span className="font-mono">{agent.repo_url}</span>) before using it, and changes nothing in it.
              </p>
            </div>
          ) : (
            <div className="flex flex-wrap items-center gap-3">
              <button type="button" disabled={busy} onClick={() => setChoosing(true)}
                className="text-[12px] text-primary hover:underline disabled:opacity-50"
                data-testid={`runner-agent-code-choose-${agent.slug}`}>
                Use a folder I already have
              </button>
              <button type="button" disabled={busy} onClick={() => ask()}
                className="text-[12px] text-primary hover:underline disabled:opacity-50"
                data-testid={`runner-agent-code-download-${agent.slug}`}>
                Download it
              </button>
            </div>
          )}
        </>
      )}
      {err && <p className="m-0 text-[12px] text-destructive">{err}</p>}
    </div>
  )
}
