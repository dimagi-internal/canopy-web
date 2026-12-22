import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Plus } from 'lucide-react'
import {
  Button,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import { createSession, type ChatSession } from '@/api/chat'
import { getAgentPinnableRunners, getAgentRoutePreview, listMyAgents, type AgentOut, type AgentPinnableRunnerOut } from '@/api/agents'
import { listRunners, type RunnerOut } from '@/api/harness'
import {
  FLEET_VALUE_PREFIX,
  fleetMemberInService,
  fleetOptionLabel,
  groupFleets,
  machineOptionLabel,
  onlineSessionCapableRunners,
  parseRunnerChoice,
  repoChoices,
  runnerOptionLabel,
  type FleetFields,
  type RepoChoice,
} from './runnerEligibility'
import { scopedPath } from '../../lib/scopedLinks'
import { cliLabel } from '../../lib/clis'
import { offeredForNewSessions } from '../../lib/newSessionAgents'
import { CREATE_BUTTON, CreatePlus } from '@/components/CreateButton'
import { useOperatorCheck } from '@/workspace/useOperatorCheck'

// The "Run on" picker's pending target — set when the user picks an agent or
// project from the menu, before they've confirmed a runner + Start.
export type NewChatTarget =
  | { kind: 'agent'; agent: AgentOut }
  | { kind: 'project'; project: RepoChoice }

/**
 * THE agent picker, everywhere a session starts (Home's "Ask an agent", Sessions'
 * "New session", the supervisor feed, /ide): "Which agent?", then the button reads
 * "Ask <agent>" (docs/ui-vocabulary.md); a menu opened on a known agent skips
 * straight to "Ask <agent>".
 *
 * "+ New session": pick an agent (or a repo, for an agentless project chat), pick
 * where it runs, start. CROSS-WORKSPACE — an agent chat is created in the
 * agent's own workspace, a repo chat in its runner's. One implementation, two
 * entry points: the Sessions list and the supervisor feed.
 *
 * The repos offered are the ones the fleet's online, session-capable runners
 * offer this person (`repoChoices`), each in the workspace it would start in.
 * `agents` and `runners` may be passed by a caller that already loaded them;
 * otherwise the menu loads them itself (Home passes neither). `onCreated` replaces the default of opening the new
 * chat at `/w/<ws>/sessions/<id>` (/ide opens it in place). `target` skips the
 * list and opens straight on the "Run on" step for that agent or repo (/ide's
 * per-project +); with no `label` the trigger is the + alone.
 */
export function NewChatMenu({
  agents: agentsProp,
  runners: runnersProp,
  onError,
  onCreated,
  label: labelProp,
  target,
  title,
  className,
  iconOnPhone = false,
}: {
  agents?: readonly AgentOut[]
  runners?: readonly RunnerOut[] | null
  onError: (message: string) => void
  onCreated?: (session: ChatSession) => void
  label?: string
  target?: NewChatTarget
  title?: string
  className?: string
  /** Below `sm` show the + alone (the label stays as its accessible name), so a
   *  toolbar row keeps its room for the search box. */
  iconOnPhone?: boolean
}) {
  // The words for starting one (docs/ui-vocabulary.md): "Ask <agent>" when the
  // agent is known, else "New session". "" keeps the + alone.
  const label = labelProp ?? (target?.kind === 'agent' ? `Ask ${target.agent.name}` : 'New session')
  const navigate = useNavigate()
  const [ownRunners, setOwnRunners] = useState<RunnerOut[] | null>(null)
  const [ownAgents, setOwnAgents] = useState<AgentOut[]>([])
  // Only general-purpose agents are offered for a new session; a specialist (an
  // advisor reached by email) is still reachable through `target`, e.g. its own page.
  const agents = useMemo(() => offeredForNewSessions(agentsProp ?? ownAgents), [agentsProp, ownAgents])
  const fleetRunners = runnersProp ?? ownRunners
  const projects = useMemo(() => repoChoices(fleetRunners ?? []), [fleetRunners])
  const [creating, setCreating] = useState(false)
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState<NewChatTarget | null>(null)
  const [agentRunnerOptions, setAgentRunnerOptions] = useState<AgentPinnableRunnerOut[]>([])
  const [runnersLoading, setRunnersLoading] = useState(false)
  // What "Auto" does for this chat right now, in one line (null until read).
  const [autoSummary, setAutoSummary] = useState<string | null>(null)
  // Which box an agent runs on is operator machinery (the
  // "Where a session runs" row of docs/ui-vocabulary.md): a member asking an agent
  // gets Auto without a list of other people's runner names. A repo chat's
  // choices are the boxes the viewer administers themselves, so it keeps its picker.
  const operatorIn = useOperatorCheck()
  const showRunOn = pending?.kind === 'project' || (pending?.kind === 'agent' && operatorIn(pending.agent.workspace))
  const [selectedRunnerId, setSelectedRunnerId] = useState('')
  // "" = the agent's default CLI; offered only when it is set up for more than one.
  const [selectedCli, setSelectedCli] = useState('')
  // A runner fleet is one choice; its machines are listed only when asked for.
  const [showMachines, setShowMachines] = useState(false)

  useEffect(() => {
    if (runnersProp !== undefined) return
    let live = true
    listRunners()
      .then((r) => { if (live) setOwnRunners(r) })
      .catch(() => { if (live) setOwnRunners([]) /* agents alone still make a usable menu */ })
    return () => {
      live = false
    }
  }, [runnersProp])

  useEffect(() => {
    if (agentsProp !== undefined) return
    let live = true
    listMyAgents({ limit: 100 })
      .then((page) => { if (live) setOwnAgents(page.items) })
      .catch(() => { /* repos alone still make a usable menu */ })
    return () => {
      live = false
    }
  }, [agentsProp])

  const start = useCallback(
    (args: Parameters<typeof createSession>[0]) => {
      setCreating(true)
      createSession(args)
        .then((s) => {
          if (onCreated) {
            setCreating(false)
            setOpen(false)
            setPending(null)
            setSelectedRunnerId('')
            onCreated(s)
          } else {
            navigate(scopedPath(s.workspace, `/sessions/${s.id}`))
          }
        })
        .catch((err: unknown) => {
          onError(err instanceof Error ? err.message : 'could not start chat')
          setCreating(false)
        })
    },
    [navigate, onError, onCreated],
  )

  // Reset the "Run on" step, e.g. when the menu closes.
  const resetPending = useCallback(() => {
    setPending(null)
    setSelectedRunnerId('')
    setSelectedCli('')
    setShowMachines(false)
  }, [])

  // pickAgent is an event handler, not an effect, so there's no cleanup
  // function to cancel a stale in-flight fetch — a ref tracking the
  // currently-picked slug lets a late response check whether it's still
  // wanted before applying, so rapidly switching agents can't have a slower
  // earlier response overwrite a newer pick's runner options.
  const pickedAgentSlugRef = useRef<string | null>(null)

  const pickAgent = useCallback((agent: AgentOut) => {
    setSelectedRunnerId('')
    setSelectedCli('')
    setPending({ kind: 'agent', agent })
    setRunnersLoading(true)
    pickedAgentSlugRef.current = agent.slug
    // Every box the caller may choose for this agent, not just its runner order:
    // choosing one pins the chat there past the order and any strict rule, and
    // the server answers which boxes the placement gates would accept.
    setAutoSummary(null)
    getAgentRoutePreview(agent.slug, agent.workspace ?? undefined)
      .then((p) => { if (pickedAgentSlugRef.current === agent.slug) setAutoSummary(p.summary) })
      .catch(() => {})
    getAgentPinnableRunners(agent.slug, agent.workspace ?? undefined)
      .then((options) => {
        if (pickedAgentSlugRef.current === agent.slug) setAgentRunnerOptions(options)
      })
      .catch(() => {
        if (pickedAgentSlugRef.current === agent.slug) setAgentRunnerOptions([])
      })
      .finally(() => {
        if (pickedAgentSlugRef.current === agent.slug) setRunnersLoading(false)
      })
  }, [])

  // The boxes offered for a project chat, read ONCE when the repo is picked.
  // The fleet list is re-polled under an open menu (/ide every 15s and on window
  // focus, which opening a native <select> popup can itself trigger) and arrives
  // in heartbeat order, so a live list reshuffled while the popup was up — and
  // the popup answers by position, so a click on one box selected another.
  const fleetRunnersRef = useRef(fleetRunners)
  fleetRunnersRef.current = fleetRunners
  const [projectRunnerOptions, setProjectRunnerOptions] = useState<RunnerOut[]>([])

  const pickProject = useCallback((project: RepoChoice) => {
    setSelectedRunnerId('')
    setProjectRunnerOptions(projectRunners(fleetRunnersRef.current ?? [], project))
    setPending({ kind: 'project', project })
  }, [])

  const confirmStart = useCallback(() => {
    if (!pending) return
    // A runner, or a fleet whose machine the server picks.
    const { runnerId, fleetId } = parseRunnerChoice(selectedRunnerId)
    if (pending.kind === 'agent') {
      start({
        agentSlug: pending.agent.slug,
        workspace: pending.agent.workspace ?? undefined,
        runnerId,
        fleetId,
        cli: selectedCli || undefined,
      })
    } else {
      start({ project: pending.project.slug, workspace: pending.project.workspace ?? undefined, runnerId, fleetId })
    }
  }, [pending, selectedRunnerId, selectedCli, start])

  // Whether the boxes on offer include a fleet: only then is "Pick a machine" offered.
  const offersFleet = pending?.kind === 'agent'
    ? agentRunnerOptions.some((r) => r.fleet_id && r.in_service !== false)
    : projectRunnerOptions.some((r) => r.fleet_id && fleetMemberInService(r))
  const toggleMachines = () => {
    // Hiding the machines again leaves a chosen one's fleet chosen, not a hidden option.
    if (showMachines) {
      const options: readonly (FleetFields & { id?: string; runner_id?: string })[] =
        pending?.kind === 'agent' ? agentRunnerOptions : projectRunnerOptions
      const picked = options.find((r) => (r.runner_id ?? r.id) === selectedRunnerId)
      if (picked?.fleet_id) setSelectedRunnerId(`${FLEET_VALUE_PREFIX}${picked.fleet_id}`)
    }
    setShowMachines((v) => !v)
  }

  return (
    <DropdownMenu
      open={open}
      onOpenChange={(next: boolean) => {
        setOpen(next)
        if (!next) resetPending()
        else if (target?.kind === 'agent') pickAgent(target.agent)
        else if (target?.kind === 'project') pickProject(target.project)
      }}
    >
      <DropdownMenuTrigger
        render={
          <Button
            size={CREATE_BUTTON.size}
            variant={label ? CREATE_BUTTON.variant : 'ghost'}
            disabled={creating || (!target && agents.length === 0 && projects.length === 0)}
            data-testid="new-chat"
            title={title}
            aria-label={label ? (iconOnPhone ? label : undefined) : title}
            className={className}
          />
        }
      >
        {label ? (iconOnPhone ? <Plus className="h-4 w-4 sm:mr-1" aria-hidden /> : <CreatePlus />) : <Plus className="h-3.5 w-3.5" />}
        {label && iconOnPhone ? <span className="hidden sm:inline">{label}</span> : label}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-h-80 w-72 max-w-[calc(100vw-1rem)] overflow-y-auto">
        {!pending ? (
          <>
            <DropdownMenuLabel>Which agent?</DropdownMenuLabel>
            {agents.length === 0 && projects.length === 0 && <DropdownMenuItem disabled>No agents available</DropdownMenuItem>}
            {agents.map((a) => (
              <DropdownMenuItem
                key={`${a.workspace}/${a.slug}`}
                closeOnClick={false}
                onClick={() => pickAgent(a)}
              >
                {a.name}
                {a.workspace ? <span className="ml-2 text-xs text-muted-foreground">{a.workspace}</span> : null}
              </DropdownMenuItem>
            ))}
            {projects.length > 0 && (
              <>
                <DropdownMenuSeparator />
                <DropdownMenuLabel>Repos</DropdownMenuLabel>
                {projects.map((p) => (
                  <DropdownMenuItem
                    key={`${p.workspace}/${p.slug}`}
                    closeOnClick={false}
                    onClick={() => pickProject(p)}
                  >
                    {p.slug}
                    {p.workspace ? <span className="ml-2 text-xs text-muted-foreground">{p.workspace}</span> : null}
                  </DropdownMenuItem>
                ))}
              </>
            )}
          </>
        ) : (
          <div className="flex flex-col gap-2 px-2 py-1.5" data-testid="run-on-picker">
            <div className="text-sm text-foreground">
              {pending.kind === 'agent' ? pending.agent.name : pending.project.slug}
            </div>
            {showRunOn && (
            <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
              Run on
              <select
                value={selectedRunnerId}
                onChange={(e) => setSelectedRunnerId(e.target.value)}
                disabled={runnersLoading}
                // What Auto does is a hover hint, not a line of text: a long runner-order
                // explanation stretched the whole menu across the screen.
                title={pending.kind === 'agent' && selectedRunnerId === '' && autoSummary ? `Auto: ${autoSummary}` : undefined}
                className="rounded-md border border-input bg-background px-1.5 py-1 text-[12px] text-foreground"
                data-testid="run-on-select"
              >
                <option value="">Auto</option>
                {pending.kind === 'agent'
                  ? <AgentRunnerOptions agent={pending.agent.name} runners={agentRunnerOptions} showMachines={showMachines} />
                  : <ChoiceOptions
                      runners={projectRunnerOptions}
                      inService={fleetMemberInService}
                      showMachines={showMachines}
                      id={(r) => r.id}
                      label={(r) => `● ${runnerOptionLabel(r)}`}
                    />}
              </select>
            </label>
            )}
            {showRunOn && offersFleet && (
              <button
                type="button"
                onClick={toggleMachines}
                className="self-start text-[11px] text-muted-foreground hover:text-foreground"
                data-testid="run-on-machines"
                title="A fleet picks its machine for you. List its machines to choose one yourself."
              >
                {showMachines ? 'Hide machines' : 'Pick a machine…'}
              </button>
            )}
            {pending.kind === 'agent' && (pending.agent.clis ?? []).length > 1 && (
              <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
                Agent CLI
                <select
                  value={selectedCli}
                  onChange={(e) => setSelectedCli(e.target.value)}
                  className="rounded-md border border-input bg-background px-1.5 py-1 text-[12px] text-foreground"
                  data-testid="new-chat-cli"
                >
                  {(pending.agent.clis ?? []).map((cli, i) => (
                    <option key={cli} value={i === 0 ? '' : cli}>
                      {cliLabel(cli)}{i === 0 ? ' (default)' : ''}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <div className="flex items-center gap-2">
              <Button size="sm" disabled={creating} onClick={confirmStart}>
                {pending.kind === 'agent' ? `Ask ${pending.agent.name}` : 'Start session'}
              </Button>
              {!target && (
                <button
                  type="button"
                  onClick={resetPending}
                  className="text-[11px] text-muted-foreground hover:text-foreground"
                >
                  Back
                </button>
              )}
            </div>
          </div>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}


/**
 * A picker's options: each runner by itself, and each runner fleet ONCE ("dimagi-fleet-1
 * · fleet", value `fleet:<id>`: the server picks its machine). With `showMachines` a
 * fleet's machines follow it ("↳ on 0728ee"), to choose one yourself. Machines that do
 * not take a chat now (a spare, one being deleted or leaving) are never offered.
 */
function ChoiceOptions<T extends FleetFields>({
  runners,
  inService,
  showMachines,
  id,
  label,
}: {
  runners: readonly T[]
  inService: (r: T) => boolean
  showMachines: boolean
  id: (r: T) => string
  label: (r: T) => string
}) {
  return (
    <>
      {groupFleets(runners, inService).flatMap((e) =>
        e.kind === 'runner'
          ? [<option key={id(e.runner)} value={id(e.runner)}>{label(e.runner)}</option>]
          : [
              <option key={`fleet-${e.fleet.id}`} value={`${FLEET_VALUE_PREFIX}${e.fleet.id}`}>
                ● {fleetOptionLabel(e.fleet.name)}
              </option>,
              ...(showMachines
                ? e.fleet.members.map((m) => (
                    <option key={id(m)} value={id(m)}>
                      {'\u00a0\u00a0\u00a0'}↳ {machineOptionLabel(m)}
                    </option>
                  ))
                : []),
            ],
      )}
    </>
  )
}


/** The agent's runner order, then the other boxes the caller may choose — each
 *  group only when it has a box, so an agent with no order reads as one list. A
 *  fleet is one choice, in the order when any of its machines is. */
function AgentRunnerOptions({ agent, runners, showMachines }: {
  agent: string
  runners: readonly AgentPinnableRunnerOut[]
  showMachines: boolean
}) {
  const ranked = new Set(runners.filter((r) => r.rank != null).map((r) => r.fleet_id || r.runner_id))
  const inOrder = (r: AgentPinnableRunnerOut) => ranked.has(r.fleet_id || r.runner_id)
  const options = (rows: readonly AgentPinnableRunnerOut[]) => (
    <ChoiceOptions
      runners={rows}
      inService={(r) => r.in_service !== false}
      showMachines={showMachines}
      id={(r) => r.runner_id}
      label={(r) => `${r.online ? '●' : '○'} ${r.runner_name}`}
    />
  )
  const ordered = runners.filter(inOrder)
  const others = runners.filter((r) => !inOrder(r))
  if (!ordered.length || !others.length) return options(runners)
  return (
    <>
      <optgroup label={`${agent}'s runner order`}>{options(ordered)}</optgroup>
      <optgroup label="Other runners you can use">{options(others)}</optgroup>
    </>
  )
}


/** The boxes a project chat on this repo, in this workspace, may be started on,
 *  by name: online + sessions-capable (only those can execute a chat turn at all),
 *  offering the repo there (no other box could claim it), and administered by you
 *  (choosing a box for a project chat needs that; the server refuses any other). */
export function projectRunners(fleet: readonly RunnerOut[], repo: RepoChoice): RunnerOut[] {
  return onlineSessionCapableRunners(fleet)
    .filter((r) => r.can_administer && (r.repo_workspaces?.[repo.slug] ?? []).includes(repo.workspace ?? ''))
    .sort((a, b) => a.name.localeCompare(b.name))
}
