// Pure helpers for "which runners can execute a chat turn" — shared by the
// new-chat "Run on" picker (ChatSessionsPanel) and the offline-runner
// placement banner (ChatPage). Kept pure so both surfaces stay unit-testable
// without mounting React.
import type { RunnerOut } from "@/api/harness";
import { scopedPath } from "@/lib/scopedLinks";

/**
 * Only a session-CAPABLE runner (capabilities.sessions === true) can execute
 * a chat turn — a runner without that capability would just leave the turn
 * QUEUED forever if picked. `RunnerOut.capabilities` is a caller-reported
 * bag of unknowns, so this checks it defensively rather than trusting the
 * shape.
 */
export function isSessionCapable(runner: Pick<RunnerOut, "capabilities">): boolean {
  return runner.capabilities?.sessions === true;
}

/**
 * A directed-only box (`directed`, a runner administrator's setting — a test box
 * pairs with it on — or a PRIVATE runner, its owner's own machine) takes only
 * what is put on it: turns pinned to it and chats bound to it — never routed
 * work. Mirrors the server's `Runner.directed_only`. It is still session-capable,
 * so it is offered for a chat (a chat started on it binds to it), labelled so
 * nobody mistakes it for a box that shares load.
 */
export function isDirectedOnly(runner: { private?: boolean; directed?: boolean }): boolean {
  return runner.private === true || runner.directed === true;
}

/** A runner flag as a person reads it: `sensitive_data` → "sensitive-data". */
export function runnerFlagLabel(flag: string): string {
  return flag.replace(/_/g, "-");
}

/** A runner's name as a picker offers it, marked when it is directed-only. */
export function runnerOptionLabel(
  runner: Pick<RunnerOut, "name"> & { private?: boolean; directed?: boolean },
): string {
  return isDirectedOnly(runner) ? `${runner.name} · directed only` : runner.name;
}

/**
 * Whether a runner declares every flag a conversation requires (e.g. `sensitive_data`,
 * from `SessionOut.runner_requirements`). The server refuses a placement that
 * fails this, so offering one would only produce an error.
 */
export function satisfiesRequirements(
  runner: { flags?: readonly string[] | null },
  requires: readonly string[] | null | undefined,
): boolean {
  const flags = runner.flags ?? [];
  return (requires ?? []).every((f) => flags.includes(f));
}

/** Online + session-capable runners from the fleet — the eligible set for
 * directed placement (new-chat "Run on" for a project chat, and the offline
 * banner's "Continue on…") — narrowed to those satisfying the conversation's
 * runner requirements when it has any. */
export function onlineSessionCapableRunners(
  fleet: readonly RunnerOut[],
  requires: readonly string[] | null | undefined = [],
): RunnerOut[] {
  return fleet.filter(
    (r) => r.status === "online" && isSessionCapable(r) && satisfiesRequirements(r, requires),
  );
}

/**
 * A repo an agentless (project) chat can be started on, and the workspace it
 * starts in: one its box's owner assigned the repo to, that you can start it in.
 */
export type RepoChoice = { slug: string; workspace: string | null }

/**
 * The repos a project chat can actually be started on, one per workspace, sorted
 * by name: what the online, session-capable runners offer you
 * (`RunnerOut.repo_workspaces`, which the server works out from where each repo's
 * owner assigned it, the workspace's runner order and what you administer). A repo
 * offered here is one some box would take from you in that workspace.
 */
export function repoChoices(fleet: readonly RunnerOut[]): RepoChoice[] {
  const by = new Map<string, RepoChoice>();
  for (const r of onlineSessionCapableRunners(fleet)) {
    for (const [slug, workspaces] of Object.entries(r.repo_workspaces ?? {})) {
      for (const workspace of workspaces) by.set(`${workspace}/${slug}`, { slug, workspace });
    }
  }
  return [...by.values()].sort(
    (a, b) => a.slug.localeCompare(b.slug) || (a.workspace ?? '').localeCompare(b.workspace ?? ''),
  );
}

/**
 * The liveness half of a session payload — the two fields `_out` computes from
 * the binding's runner. Structural rather than the whole SessionOut so these
 * helpers stay testable from a two-key literal.
 */
export type SessionRunnerLiveness = {
  runner_online?: boolean | null
  runner_status?: string | null
  /** Whether an agent is blocked on a human here. Read only by `parkedSummary`,
   *  so a caller with no such field still type-checks. */
  waiting_on_you?: boolean | null
}

/**
 * Why a session's runner cannot take a message, or null when it can.
 *
 * `paused` and `offline` read the same to the server (both are "not ONLINE", so
 * `claim_next_turn` refuses either) but mean opposite things to a human: a pause
 * is a decision someone made and can undo from the Runners tab, while offline is
 * a box to go look at. Naming only the bool would collapse them.
 */
export function parkedReason(session: SessionRunnerLiveness): 'paused' | 'offline' | null {
  if (session.runner_online !== false) return null   // null/undefined = unbound, nothing to be offline
  return session.runner_status === 'paused' ? 'paused' : 'offline'
}

/**
 * Split a session list into the ones whose runner can act and the ones parked
 * behind a paused/offline runner. UNBOUND sessions count as live: a web chat
 * that has never sent has no runner yet and gets one when it does — hiding it
 * would make a brand-new chat vanish the moment you created it.
 */
export function partitionByRunnerReachability<T extends SessionRunnerLiveness>(
  sessions: readonly T[],
): { live: T[]; parked: T[] } {
  const live: T[] = []
  const parked: T[] = []
  for (const s of sessions) (parkedReason(s) ? parked : live).push(s)
  return { live, parked }
}

/** One line explaining what the default list is holding back — named by reason
 * when they agree, generic when a pause and a dead box are both in there.
 *
 * Names the WAITING ones specifically, because the "N waiting on you" count in
 * the heading is deliberately taken over the whole list while this filter hides
 * part of it. Without saying so, the panel reports somebody is waiting and then
 * shows nothing waiting — a dead end with no next move. The count stays whole-list; this is what makes it followable. */
export function parkedSummary(parked: readonly SessionRunnerLiveness[]): string {
  if (parked.length === 0) return ''
  const reasons = new Set(parked.map(parkedReason))
  const why = reasons.size === 1 ? `runner ${[...reasons][0]}` : 'runner unavailable'
  const waiting = parked.filter((s) => s.waiting_on_you).length
  const tail = waiting > 0 ? ` · ${waiting} waiting on you` : ''
  return `${parked.length} hidden — ${why}${tail}`
}

/**
 * The fleet row for a session's bound runner, or null.
 *
 * The session payload carries the runner's NAME but not its id, and acting on a
 * runner (resume) needs the id — so the name is matched against the fleet list.
 * Null when the fleet hasn't
 * loaded, when the name is absent, or when the runner isn't in the caller's
 * fleet at all (retired, or owned by someone else) — every one of which means
 * "you cannot act on it from here", which is what the caller does with this.
 */
export function findBoundRunner<T extends { name: string }>(
  runnerName: string | null | undefined,
  fleet: readonly T[],
): T | null {
  if (!runnerName) return null
  return fleet.find((r) => r.name === runnerName) ?? null
}

// ── Runner fleets as one choice ─────────────────────────────────────────────
// A fleet (`apps/harness/fleets.py`) is several interchangeable machines, each its
// own runner, cycled often. A picker offers the FLEET once ("dimagi-fleet-1 ·
// fleet") and the server picks its machine (`placement.fleet_member_for`); its
// machines are listed only on request, and only those that take a chat now.

/** The fleet fields a picker groups by, on a `RunnerOut` or an agent's pinnable runner. */
export type FleetFields = {
  fleet_id?: string | null
  fleet_name?: string | null
  instance_id?: string | null
}

/** A machine's short id, as people read it: `i-0728ee16060fbf524` → `0728ee`. */
export function machineShortId(instanceId: string | null | undefined): string {
  return (instanceId ?? '').replace(/^i-/, '').slice(0, 6)
}

/** "dimagi-fleet-1 · fleet": the one entry a fleet gets. */
export function fleetOptionLabel(name: string): string {
  return `${name} · fleet`
}

/** "on 0728ee": one machine of a fleet, under its fleet. */
export function machineOptionLabel(runner: FleetFields): string {
  return `on ${machineShortId(runner.instance_id)}`
}

/**
 * Whether a runner from the fleet list (`RunnerOut`) takes a chat now. Always
 * true for a runner that is no fleet's (the caller's own online filter decides);
 * a fleet machine must be in service (`power` on: never a spare, nor one being
 * deleted), online and not leaving. Mirrors `harness.fleets.in_service`.
 */
export function fleetMemberInService(
  runner: FleetFields & { power?: string | null; status?: string | null; leaving?: boolean | null },
): boolean {
  if (!runner.fleet_id) return true
  return runner.power === 'on' && runner.status === 'online' && !runner.leaving
}

/** One fleet in a picker: its id, its name, and its machines that take a chat now. */
export type FleetChoice<T> = { id: string; name: string; members: T[] }

/**
 * Split a picker's runners into the ones offered by themselves and one choice per
 * fleet, in the order they came (a fleet takes the place of its first machine).
 * Machines `inService` says no to are dropped, and a fleet left with none is not
 * offered: a spare, a machine being deleted or one leaving is never a choice.
 */
export function groupFleets<T extends FleetFields>(
  runners: readonly T[],
  inService: (r: T) => boolean = () => true,
): Array<{ kind: 'runner'; runner: T } | { kind: 'fleet'; fleet: FleetChoice<T> }> {
  const out: Array<{ kind: 'runner'; runner: T } | { kind: 'fleet'; fleet: FleetChoice<T> }> = []
  const fleets = new Map<string, FleetChoice<T>>()
  for (const r of runners) {
    if (!r.fleet_id) {
      out.push({ kind: 'runner', runner: r })
      continue
    }
    if (!inService(r)) continue
    let f = fleets.get(r.fleet_id)
    if (!f) {
      f = { id: r.fleet_id, name: r.fleet_name || 'fleet', members: [] }
      fleets.set(r.fleet_id, f)
      out.push({ kind: 'fleet', fleet: f })
    }
    f.members.push(r)
  }
  for (const f of fleets.values()) f.members.sort((a, b) => machineShortId(a.instance_id).localeCompare(machineShortId(b.instance_id)))
  return out
}

/** A picker `<option>` value for a fleet; any other value is a runner id. */
export const FLEET_VALUE_PREFIX = 'fleet:'

/** What a picker's value asks for: a runner, a fleet, or neither ("" = Auto). */
export function parseRunnerChoice(value: string): { runnerId?: string; fleetId?: string } {
  if (!value) return {}
  if (value.startsWith(FLEET_VALUE_PREFIX)) return { fleetId: value.slice(FLEET_VALUE_PREFIX.length) }
  return { runnerId: value }
}

/** The fleet and machine a session runs on (`SessionOut.runner_fleet`). */
export type SessionRunnerFleet = { id: string; name: string; workspace: string; instance_id: string }

/** "dimagi-fleet-1 · on 0728ee": where a session on a fleet runs. */
export function fleetMachineLabel(fleet: SessionRunnerFleet): string {
  return `${fleet.name} · ${machineOptionLabel(fleet)}`
}

/** The page of that machine, under its fleet's page. */
export function fleetMachinePath(fleet: SessionRunnerFleet): string {
  return scopedPath(fleet.workspace, `/settings/topology/fleets/${encodeURIComponent(fleet.id)}/machines/${encodeURIComponent(fleet.instance_id)}`)
}
