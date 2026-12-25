// Readiness-drill API client — a runner-admin-gated fan-out of pinned doctor
// turns per agent (the owner, or a RunnerAdmin who also administers the agent),
// so a runner's operators can confirm it can actually claim work for the agents
// assigned to it before relying on it. Separate from ./harness
// (the runner registry) to keep the drill surface distinct and easy to find.
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type RunnerDrillOut = components['schemas']['RunnerDrillOut']
export type DrillCheck = components['schemas']['DrillCheck']

// openapi-fetch's Readable<T> helper degrades `readonly Foo[]` into an ArrayLike-shaped
// object (numeric index + length, no Symbol.iterator), at every depth — see ./agents.ts's
// toPage comment. Array.from rebuilds real arrays rather than casting.
type Row = Omit<RunnerDrillOut, 'checks'> & { readonly checks: ArrayLike<DrillCheck> }

function toRows(rows: ArrayLike<Row>): RunnerDrillOut[] {
  return Array.from(rows, (r) => ({ ...r, checks: Array.from(r.checks) }))
}

// Fan out a readiness drill for this runner. Default (omitted/empty `agents`)
// drills every agent assigned to the runner; the server returns one
// RunnerDrillOut per (runner, agent) pair drilled.
export async function startDrill(
  runnerId: string,
  agents?: readonly string[],
): Promise<RunnerDrillOut[]> {
  const res = await apiV2.POST('/api/harness/runners/{runner_id}/drill', {
    params: { path: { runner_id: runnerId } },
    body: { agents: agents ? [...agents] : null },
  })
  return toRows(unwrap(res, 'startDrill'))
}

// List this runner's drill outcomes across all its (runner, agent) pairs.
export async function listDrills(runnerId: string): Promise<RunnerDrillOut[]> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/drills', {
    params: { path: { runner_id: runnerId } },
  })
  return toRows(unwrap(res, 'listDrills'))
}
